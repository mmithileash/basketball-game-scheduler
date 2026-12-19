import json
import logging
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any

import boto3

from common.bedrock_client import parse_admin_email
from common.config import load_config
from common.date_utils import (
    game_start,
    parse_start_time,
    sfn_timestamps_for_game,
    week_start_for_date,
)
from common.policy import default_policy, fixed_policy
from common.dynamo import (
    add_player,
    create_game,
    deactivate_player,
    get_active_players,
    get_game_status,
    get_roster,
    is_admin,
    pre_cancel_game,
    reactivate_player,
    set_admin_confirmed_slot,
    set_week_no_game,
    update_game_status,
)
from common.email_service import (
    send_admin_cancelled_broadcast,
    send_email,
    send_no_game_this_week,
)
from common.email_utils import fetch_email_from_s3

_s3_client = None
_sfn_client = None


def _get_sfn_client():
    global _sfn_client
    if _sfn_client is None:
        _sfn_client = boto3.client("stepfunctions")
    return _sfn_client


# One shared "now" for the guard and the lifecycle timestamps, so there's no
# clock skew between "passed the 48h guard" and "computed the waits". A helper
# (not an inline datetime.now) so tests can pin the instant.
def _now() -> datetime:
    return datetime.now(timezone.utc)


# A game must start at least this far from "now" to have room for a real
# announce-and-confirm cycle. Exactly 48h is allowed (t=0, announce at creation).
_MIN_LEAD = timedelta(hours=48)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


def _resolve_location(
    game_date: str, game_info: dict[str, Any], problems: list[str]
) -> dict[str, Any] | None:
    """Classify a game's venue: override, default, or partial.

    A custom venue is both-or-neither: the admin must supply both a name and a
    valid (http/https) map URL. Returns the {name, mapUrl} override when both are
    present, None to fall back to the configured default when neither is, and
    appends to `problems` (holding the whole batch) when the pair is incomplete.
    """
    name = game_info.get("location")
    map_url = game_info.get("mapUrl")
    has_valid_url = isinstance(map_url, str) and map_url.startswith(("http://", "https://"))

    if name and has_valid_url:
        return {"name": name, "mapUrl": map_url}
    if not name and not map_url:
        return None
    if name:
        problems.append(
            f"  - {game_date}: you named the venue '{name}' but didn't give a valid map link."
        )
    else:
        problems.append(
            f"  - {game_date}: you gave a map link but didn't name the venue."
        )
    return None


def _resolve_hourly_rate(
    game_date: str, game_info: dict[str, Any], problems: list[str]
) -> float | None:
    """Classify a game's per-hour cost: override, default, or invalid.

    Returns the admin's rate (a non-negative number; 0 = a free game) when one
    was given, None to fall back to the configured default when the admin said
    nothing, and appends to `problems` (holding the whole batch) when the value
    is negative or non-numeric — the same fail-loud discipline as the timing and
    venue checks.
    """
    cost = game_info.get("costPerHour")
    if cost is None:
        return None
    # Coerce numbers and numeric strings (the model occasionally stringifies the
    # rate, or prefixes a euro sign); a bool or anything genuinely unparseable is
    # rejected. `None` from here means "couldn't read it".
    rate: float | None
    if isinstance(cost, bool):
        rate = None
    elif isinstance(cost, (int, float)):
        rate = float(cost)
    elif isinstance(cost, str):
        try:
            rate = float(cost.strip().lstrip("€").strip())
        except ValueError:
            rate = None
    else:
        rate = None

    if rate is None:
        problems.append(
            f"  - {game_date}: I couldn't read the cost '{cost}'. Please give a "
            f"per-hour cost as a number, e.g. '€45 per hour'."
        )
        return None
    if rate < 0:
        problems.append(
            f"  - {game_date}: the cost can't be negative. Please give a per-hour "
            f"cost of €0 or more (€0 for a free game)."
        )
        return None
    return rate


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda handler: process admin command emails."""
    s3_record = event["Records"][0]["s3"]
    bucket = s3_record["bucket"]["name"]
    key = s3_record["object"]["key"]

    logger.info(f"Processing admin email from S3: {bucket}/{key}")

    sender_email, subject, body = fetch_email_from_s3(bucket, key)
    if not subject:
        subject = "Admin Command"
    logger.info(f"Admin email from {sender_email}, subject: {subject}")

    if not is_admin(sender_email):
        logger.warning(f"Rejected non-admin sender: {sender_email}")
        send_email(
            sender_email,
            f"Re: {subject}",
            "You are not authorised to send admin commands. "
            "Please contact the organiser if you believe this is an error.",
        )
        return {"statusCode": 403, "body": "Not authorised"}

    parsed = parse_admin_email(body, sender_email)
    intent = parsed["intent"]

    logger.info(f"Admin intent from {sender_email}: {intent}")

    if intent == "SCHEDULE_GAMES":
        games_to_schedule = parsed.get("games", [])
        if not games_to_schedule:
            send_email(
                sender_email,
                f"Re: {subject}",
                "I couldn't parse any game dates from your message. "
                "Please specify dates like 'Tuesday July 7' or 'Saturday July 12'.",
            )
            return {"statusCode": 200, "body": "No games parsed"}

        config = load_config()
        now = _now()

        # Classify each game by how many of (start time, duration) the admin gave,
        # resolve its venue, and validate its timing against the shared "now".
        # Any problem — incomplete spec, unparseable time, or a start under 48h
        # away — holds the WHOLE batch: nothing is scheduled and the admin resends
        # one clean command.
        problems: list[str] = []
        plans: list[
            tuple[str, dict[str, Any], dict[str, Any] | None, float | None, dict[str, Any]]
        ] = []
        for game_info in games_to_schedule:
            game_date = game_info.get("date")
            if not game_date:
                continue
            start_time = game_info.get("startTime")
            duration_hours = game_info.get("durationHours")
            has_time = start_time is not None
            has_duration = duration_hours is not None

            if has_time and has_duration:
                policy = fixed_policy(
                    start_time,
                    int(duration_hours),
                    threshold=config.long_game_threshold,
                    min_players=config.min_players,
                )
            elif not has_time and not has_duration:
                policy = default_policy(config)
            else:
                missing = "duration" if has_time else "start time"
                given = f"start time {start_time}" if has_time else f"duration {duration_hours}h"
                problems.append(
                    f"  - {game_date}: you gave a {given} but no {missing}."
                )
                policy = None  # timing partial; batch already held

            location = _resolve_location(game_date, game_info, problems)
            hourly_rate = _resolve_hourly_rate(game_date, game_info, problems)

            if policy is None:
                continue

            # Anchor the game's start (shared by the guard and the lifecycle). An
            # unparseable ADMIN-supplied start time holds the batch with a clear ask
            # to restate it; a config-default time (default policy — the admin gave
            # no time) that fails to parse is a deploy misconfiguration and is left
            # to fail loudly rather than blamed on the admin.
            if has_time:
                try:
                    start = game_start(game_date, policy)
                except ValueError:
                    problems.append(
                        f"  - {game_date}: I couldn't understand the start time "
                        f"'{start_time}'. Please restate it, e.g. '7:00 PM'."
                    )
                    continue
            else:
                start = game_start(game_date, policy)

            # 48h viability guard: exactly 48h is allowed; anything closer is rejected.
            if start - now < _MIN_LEAD:
                problems.append(
                    f"  - {game_date}: that start is less than 48 hours away, too soon "
                    f"to announce and confirm a game. Please pick a later date/time."
                )
                continue

            timestamps = sfn_timestamps_for_game(game_date, policy, now)
            plans.append((game_date, policy, location, hourly_rate, timestamps))

        # Any problem holds the whole batch: create nothing, ask for a clean resend.
        if problems:
            send_email(
                sender_email,
                f"Re: {subject}",
                "I couldn't schedule your games because some couldn't be set up. "
                "A game needs either no time at all (and I'll use the default tiers) "
                "or both a start time and a duration, a custom venue needs both a name "
                "and a map link, any cost must be a per-hour amount of €0 or more, and "
                "every game must start at least 48 hours from now.\n\n"
                + "\n".join(problems)
                + "\n\nNothing was scheduled. Please resend the complete command.",
            )
            return {"statusCode": 200, "body": "Batch held"}

        sfn_arn = os.environ.get("GAME_LIFECYCLE_SFN_ARN")
        sfn = _get_sfn_client() if sfn_arn else None
        scheduled: list[str] = []
        announce_lines: list[str] = []

        for game_date, policy, location, hourly_rate, timestamps in plans:
            create_game(
                game_date,
                policy,
                location=location,
                confirm_at=timestamps["confirm_at"],
                hourly_rate=hourly_rate,
            )
            if sfn and sfn_arn:
                try:
                    sfn.start_execution(
                        stateMachineArn=sfn_arn,
                        name=f"game-{game_date}",
                        input=json.dumps(timestamps),
                    )
                    logger.info(f"Started SFN execution game-{game_date}")
                except sfn.exceptions.ExecutionAlreadyExists:
                    logger.info(f"SFN execution game-{game_date} already exists, skipping")
            scheduled.append(game_date)
            announce_date = datetime.fromisoformat(timestamps["announce_at"]).date().isoformat()
            announce_lines.append(f"  - {game_date}: players are told on {announce_date}")
            logger.info(f"Scheduled game for {game_date}")

        send_email(
            sender_email,
            f"Re: {subject}",
            f"Done. Scheduled {len(scheduled)} game(s): {', '.join(scheduled)}.\n\n"
            f"Each game's announcement goes out on the date shown below:\n"
            + "\n".join(announce_lines)
            + "\n",
        )

    elif intent == "NO_GAMES_THIS_WEEK":
        today = date.today()
        week_start_str = week_start_for_date(today).isoformat()
        set_week_no_game(week_start_str, "admin_declined")

        players = get_active_players()
        for player in players:
            try:
                send_no_game_this_week(
                    player["email"], player.get("name"), week_start_str, "admin_declined"
                )
            except Exception:
                logger.error(f"Failed to notify {player['email']}", exc_info=True)

        send_email(
            sender_email,
            f"Re: {subject}",
            f"Done. Players have been notified there are no games this week ({week_start_str}).",
        )
        logger.info(f"Admin declined games for week {week_start_str}, notified {len(players)} player(s)")

    elif intent == "CANCEL_GAME":
        game_date = parsed.get("game_date")
        if not game_date:
            send_email(
                sender_email,
                f"Re: {subject}",
                "I couldn't determine which date to cancel. "
                "Please specify a date (e.g. 'Cancel the game on 2026-04-11').",
            )
            return {"statusCode": 200, "body": "Missing date"}

        existing = get_game_status(game_date)

        if existing is None:
            pre_cancel_game(game_date)
            send_email(
                sender_email,
                f"Re: {subject}",
                f"Done. The game on {game_date} has been pre-cancelled. "
                f"Players will be notified on Monday that there is no game this week.",
            )
            logger.info(f"Pre-cancelled game for {game_date}")

        elif existing.get("status") == "OPEN":
            update_game_status(game_date, "CANCELLED")
            _stop_game_sfn_execution(game_date)
            roster = get_roster(game_date)
            reason = (parsed.get("reason") or "").strip() or None

            notified: set[str] = set()
            for status_key in ("YES", "MAYBE"):
                for player_email in roster.get(status_key, {}).get("players", {}).keys():
                    send_admin_cancelled_broadcast(
                        player_email, game_date, include_unsubscribe=True, reason=reason
                    )
                    notified.add(player_email)
                for guest in roster.get(status_key, {}).get("guests", []):
                    if guest.get("sk") == "guest#active":
                        send_admin_cancelled_broadcast(guest["pk"], game_date, reason=reason)
                        notified.add(guest["pk"])

            reason_note = f"\n\nReason given to players: {reason}" if reason else ""
            send_email(
                sender_email,
                f"Re: {subject}",
                f"Done. The game on {game_date} has been cancelled. "
                f"Notified {len(notified)} player(s) and guest(s) who had responded YES or MAYBE."
                f"{reason_note}",
            )
            logger.info(f"Cancelled open game {game_date}, notified {len(notified)} players/guests")

        else:
            send_email(
                sender_email,
                f"Re: {subject}",
                f"The game on {game_date} is already {existing.get('status')}. No changes made.",
            )

    elif intent == "CONFIRM_GAME_SLOT":
        return _confirm_game_slot(parsed, sender_email, subject)

    elif intent in ("ADD_PLAYER", "ADD_ADMIN"):
        player_email = parsed.get("email")
        player_name = parsed.get("name")
        player_is_admin = intent == "ADD_ADMIN"

        if not player_email or not player_name:
            send_email(
                sender_email,
                f"Re: {subject}",
                "Please provide both an email address and a name. "
                "Example: 'Add player alice@example.com, name Alice'",
            )
            return {"statusCode": 200, "body": "Missing email or name"}

        add_player(player_email, player_name, is_admin=player_is_admin)
        role = "admin" if player_is_admin else "player"
        send_email(
            sender_email,
            f"Re: {subject}",
            f"Done. Added {player_name} ({player_email}) as a {role}.",
        )
        logger.info(f"Added {role} {player_email}")

    elif intent == "DEACTIVATE_PLAYER":
        player_email = parsed.get("email")
        if not player_email:
            send_email(
                sender_email,
                f"Re: {subject}",
                "Please provide the email address of the player to deactivate.",
            )
            return {"statusCode": 200, "body": "Missing email"}

        try:
            deactivate_player(player_email)
            send_email(
                sender_email,
                f"Re: {subject}",
                f"Done. {player_email} has been deactivated and will no longer receive game emails.",
            )
        except ValueError as e:
            send_email(sender_email, f"Re: {subject}", f"Error: {e}")

    elif intent == "REACTIVATE_PLAYER":
        player_email = parsed.get("email")
        if not player_email:
            send_email(
                sender_email,
                f"Re: {subject}",
                "Please provide the email address of the player to reactivate.",
            )
            return {"statusCode": 200, "body": "Missing email"}

        try:
            reactivate_player(player_email)
            send_email(
                sender_email,
                f"Re: {subject}",
                f"Done. {player_email} has been reactivated and will receive future game emails.",
            )
        except ValueError as e:
            send_email(sender_email, f"Re: {subject}", f"Error: {e}")

    else:
        send_email(
            sender_email,
            f"Re: {subject}",
            "I couldn't understand that command. Available commands:\n"
            "- Schedule games: 'Tuesday and Saturday'\n"
            "- No games this week\n"
            "- Cancel the game on [date]\n"
            "- Add player [email], name [name]\n"
            "- Add admin [email], name [name]\n"
            "- Deactivate [email]\n"
            "- Reactivate [email]",
        )

    return {"statusCode": 200, "body": {"intent": intent}}


def _whole_hours(value: Any) -> int | None:
    """Coerce an LLM-reported duration to a positive whole number of hours, else None."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0 or not number.is_integer():
        return None
    return int(number)


def _confirm_game_slot(parsed: dict[str, Any], sender_email: str, subject: str) -> dict[str, Any]:
    """Lock an open game to an admin-chosen start time and duration, regardless of turnout.

    The admin's call overrides the tier window and minPlayers: the slot is written
    as a fixed policy plus an adminConfirmed flag, and the confirm step (still at
    the unchanged confirmAt) honours both. Only system-level checks remain: the
    game must be OPEN, confirmAt must not have passed, and the slot must be
    complete and parseable. Repeating the command before confirmAt overwrites.
    """
    def given(key: str) -> Any:
        # The prompt schema quotes its placeholders, so the model may echo "null".
        value = parsed.get(key)
        return None if value in (None, "", "null") else value

    game_date = given("game_date")
    start_time = given("start_time")
    raw_duration = given("duration_hours")
    duration_hours = _whole_hours(raw_duration)

    def reply(body: str, status: str) -> dict[str, Any]:
        send_email(sender_email, f"Re: {subject}", body)
        return {"statusCode": 200, "body": status}

    if not game_date or not start_time or raw_duration is None:
        return reply(
            "Please say which game, the start time and the number of hours, "
            "e.g. 'Confirm the 2026-07-11 game for 2 hours starting at 6:00 PM'.",
            "Incomplete slot",
        )
    if duration_hours is None:
        return reply(
            f"The duration must be a whole number of hours; I got "
            f"'{raw_duration}'. No changes made.",
            "Invalid duration",
        )
    try:
        parse_start_time(start_time)
    except ValueError:
        return reply(
            f"I couldn't understand the start time '{start_time}'. "
            f"Please restate it, e.g. '6:00 PM'. No changes made.",
            "Invalid start time",
        )

    game = get_game_status(game_date)
    if game is None:
        return reply(f"There is no game scheduled on {game_date}. No changes made.", "No game")
    if game.get("status") != "OPEN":
        return reply(
            f"The game on {game_date} is already {game.get('status')}. No changes made.",
            "Game not open",
        )
    # confirmedStartTime catches a frozen game even when confirmAt is absent (legacy rows).
    confirm_at = game.get("confirmAt")
    if game.get("confirmedStartTime") or (
        confirm_at and _now() >= datetime.fromisoformat(confirm_at)
    ):
        return reply(
            f"The game on {game_date} has already been confirmed, so its slot "
            f"can no longer be changed.",
            "Past confirmAt",
        )

    current = game["policy"]
    policy = fixed_policy(
        start_time,
        duration_hours,
        threshold=int(current["threshold"]),
        min_players=int(current["minPlayers"]),
    )
    if not set_admin_confirmed_slot(game_date, policy):
        return reply(
            f"The game on {game_date} was confirmed or cancelled while your request was "
            f"being processed. No changes made.",
            "Lost race to confirm step",
        )

    hours = "1 hour" if duration_hours == 1 else f"{duration_hours} hours"
    logger.info(f"Admin-confirmed slot for {game_date}: {start_time} for {hours}")
    return reply(
        f"Done. The game on {game_date} is confirmed for {start_time}, {hours}, "
        f"regardless of turnout. The confirmation email goes out at the usual RSVP "
        f"cutoff to everyone who responded (yes, no and maybe).",
        "Slot confirmed",
    )


def _stop_game_sfn_execution(game_date: str) -> None:
    """Stop the SFN execution for a game, silently ignoring if not found."""
    sfn_arn = os.environ.get("GAME_LIFECYCLE_SFN_ARN")
    if not sfn_arn:
        return
    execution_arn = sfn_arn.replace(":stateMachine:", ":execution:") + f":game-{game_date}"
    try:
        _get_sfn_client().stop_execution(
            executionArn=execution_arn,
            cause="Admin cancelled game",
        )
        logger.info(f"Stopped SFN execution game-{game_date}")
    except Exception as e:
        if "ExecutionDoesNotExist" in type(e).__name__ or "does not exist" in str(e).lower():
            logger.info(f"SFN execution game-{game_date} not found (already finished or not started)")
        else:
            logger.warning(f"Failed to stop SFN execution game-{game_date}: {e}")
