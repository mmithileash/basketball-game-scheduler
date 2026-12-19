import json
import logging
import re
from datetime import date, timedelta
from typing import Any

import boto3

from common.config import load_config

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def _extract_json(text: str) -> str:
    """Strip markdown code fences the model may wrap JSON in.

    Newer Claude models (e.g. Haiku 4.5) often return ```json ... ``` despite
    being asked for raw JSON; the leading backticks break json.loads().
    """
    return _JSON_FENCE_RE.sub("", text.strip()).strip()

_config = None
_bedrock_client = None


def _get_config():
    global _config
    if _config is None:
        _config = load_config()
    return _config


def _get_bedrock_client():
    global _bedrock_client
    if _bedrock_client is None:
        _bedrock_client = boto3.client("bedrock-runtime")
    return _bedrock_client


def _build_roster_context(roster: dict[str, Any]) -> str:
    """Build a human-readable roster summary for the LLM context."""
    lines: list[str] = []
    for status in ("YES", "NO", "MAYBE"):
        data = roster.get(status, {})
        if isinstance(data, dict):
            players = data.get("players", {})
            guests = data.get("guests", [])
        else:
            # Legacy shape fallback (email-keyed dict)
            players = data
            guests = []

        if players or guests:
            lines.append(f"{status}:")
            for email, pdata in players.items():
                name = pdata.get("name") or email
                lines.append(f"  - {name} ({email})")
            for g in guests:
                lines.append(f"  + Guest: {g['name']} (sponsor: {g.get('sponsorEmail', '')})")
        else:
            lines.append(f"{status}: (none)")
    return "\n".join(lines)


def parse_player_email(
    email_body: str,
    sender_email: str,
    roster: dict[str, Any],
) -> dict[str, Any]:
    """Use Bedrock Claude to parse a player's email reply into a structured intent.

    Returns: {
        "intent": str,  # JOIN, DECLINE, MAYBE, BRING_GUESTS, UPDATE_GUESTS, QUERY_ROSTER, QUERY_PLAYER, GUEST_CONFIRM, GUEST_DECLINE, UNCLEAR, MULTIPLE
        "guests": list[{name, contact_email}],
        "confirmed_guest_names": list[str],
        "query_target": str | None,
        "reply_draft": str,
    }
    """
    config = _get_config()
    client = _get_bedrock_client()

    roster_context = _build_roster_context(roster)

    system_prompt = (
        "You are a basketball game scheduler assistant. Your job is to interpret "
        "player email replies and determine their intent.\n\n"
        "The sender's email is: {sender_email}\n\n"
        "Current roster:\n{roster_context}\n\n"
        "Available intents:\n"
        "- JOIN: Player wants to play (e.g., 'I'm in', 'Yes', 'Count me in')\n"
        "- DECLINE: Player cannot play (e.g., 'Can't make it', 'No', 'Out')\n"
        "- MAYBE: Player is uncertain (e.g., 'Maybe', 'Not sure yet')\n"
        "- BRING_GUESTS: Player is joining AND bringing guests "
        "(e.g., 'I'm in, bringing John and Jane')\n"
        "- UPDATE_GUESTS: Player already YES but wants to change their guest list\n"
        "- QUERY_ROSTER: Player wants to know the full roster/status\n"
        "- QUERY_PLAYER: Player asks about a specific person\n"
        "- GUEST_CONFIRM: Player previously declined but is confirming some/all of their "
        "guests are still attending (e.g., 'John is still coming')\n"
        "- GUEST_DECLINE: Player previously declined and their guests are also not coming\n"
        "- UNCLEAR: The message cannot be confidently classified as any of the above. "
        "Use this rather than guessing when the player's intent is genuinely ambiguous.\n"
        "- MULTIPLE: The message asks for more than one of the above at once, including "
        "an action plus a question (e.g., 'I'm in, who else is coming?', "
        "'Count me out and tell me if Sam is playing'). BRING_GUESTS, UPDATE_GUESTS, "
        "GUEST_CONFIRM, and GUEST_DECLINE each count as a single intent even though they "
        "combine an RSVP with guest details (e.g., 'I'm in, bringing John' is BRING_GUESTS, "
        "not MULTIPLE). Only requests that match one of the intents above count; ignore "
        "greetings, small talk, and side questions that aren't listed intents "
        "(e.g., 'Yes! Same court as usual?' is JOIN).\n\n"
        "Respond with ONLY a JSON object (no markdown, no explanation):\n"
        '{{\n'
        '  "intent": "...",\n'
        '  "guests": [{{"name": "...", "contact_email": null}}],\n'
        '  "confirmed_guest_names": [],\n'
        '  "query_target": null,\n'
        '  "reply_draft": "A friendly reply to send back to the player"\n'
        '}}\n\n'
        "For BRING_GUESTS or UPDATE_GUESTS: populate 'guests' with each guest's name and "
        "their contact email if provided (null otherwise).\n"
        "For GUEST_CONFIRM: populate 'confirmed_guest_names' with the names of guests "
        "the sponsor confirmed are still attending.\n"
        "For QUERY_PLAYER, set query_target to the email or name being asked about.\n"
        "The reply_draft should be a brief, friendly response confirming the action taken."
    ).format(sender_email=sender_email, roster_context=roster_context)

    request_body = {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": 512,
        "system": system_prompt,
        "messages": [
            {"role": "user", "content": email_body},
        ],
    }

    try:
        response = client.invoke_model(
            modelId=config.bedrock_model_id,
            contentType="application/json",
            accept="application/json",
            body=json.dumps(request_body),
        )

        response_body = json.loads(response["body"].read())
        assistant_text = _extract_json(response_body["content"][0]["text"])

        # Parse the JSON response
        result = json.loads(assistant_text)

        logger.info(
            f"Result from LLM parsing {sender_email}, {result}"
        )
        # Ensure all expected fields are present with defaults
        parsed: dict[str, Any] = {
            "intent": result.get("intent", "UNCLEAR"),
            "guests": result.get("guests", []),
            "confirmed_guest_names": result.get("confirmed_guest_names", []),
            "query_target": result.get("query_target"),
            "reply_draft": result.get(
                "reply_draft", "Thanks for your reply! We've noted your response."
            ),
        }

        logger.info(
            "Parsed intent for %s: %s", sender_email, parsed["intent"]
        )
        return parsed

    except json.JSONDecodeError as e:
        logger.error("Failed to parse Bedrock response as JSON: %s", e)
        return {
            "intent": "UNCLEAR",
            "guests": [],
            "confirmed_guest_names": [],
            "query_target": None,
            "reply_draft": (
                "Thanks for your reply! I had a little trouble understanding "
                "your message. Could you reply with Yes, No, or Maybe?"
            ),
        }
    except Exception as e:
        logger.error("Error calling Bedrock: %s", e, exc_info=True)
        return {
            "intent": "UNCLEAR",
            "guests": [],
            "confirmed_guest_names": [],
            "query_target": None,
            "reply_draft": (
                "Thanks for your reply! I had some trouble processing your "
                "message. Could you reply with Yes, No, or Maybe?"
            ),
        }


def parse_admin_email(email_body: str, sender_email: str) -> dict[str, Any]:
    """Use Bedrock Claude to parse an admin command email into a structured intent.

    Returns: {
        "intent": str,  # CANCEL_GAME, SCHEDULE_GAMES, NO_GAMES_THIS_WEEK, CONFIRM_GAME_SLOT,
                        # ADD_PLAYER, ADD_ADMIN, DEACTIVATE_PLAYER, REACTIVATE_PLAYER, UNKNOWN
        "game_date": str | None,   # YYYY-MM-DD, for CANCEL_GAME / CONFIRM_GAME_SLOT
        "start_time": str | None,  # display time, for CONFIRM_GAME_SLOT
        "duration_hours": int | None,  # for CONFIRM_GAME_SLOT
        "reason": str | None,      # admin's stated cancellation reason, for CANCEL_GAME
        "email": str | None,       # Target player email, for player management commands
        "name": str | None,        # Player name, for ADD_PLAYER / ADD_ADMIN
        "is_admin": bool | None,   # True for ADD_ADMIN
        "games": list[{"date": str, "startTime": str | None, "durationHours": int | None,
                       "location": str | None, "mapUrl": str | None,
                       "costPerHour": float | None}],  # for SCHEDULE_GAMES
    }
    """
    config = _get_config()
    client = _get_bedrock_client()

    today = date.today()
    upcoming_dates = [
        f"{(today + timedelta(days=i)).isoformat()} ({(today + timedelta(days=i)).strftime('%A')})"
        for i in range(1, 15)
    ]

    system_prompt = (
        "You are an admin command parser for a basketball game scheduling system. "
        "Parse the admin's email and return a structured JSON command.\n\n"
        f"Admin sender: {sender_email}\n"
        f"Today's date: {today.isoformat()} ({today.strftime('%A')})\n"
        f"Upcoming 14 days: {', '.join(upcoming_dates)}\n\n"
        "Available intents:\n"
        "- SCHEDULE_GAMES: Admin wants to schedule one or more games for specific dates\n"
        "- NO_GAMES_THIS_WEEK: Admin explicitly declines to schedule any games this week\n"
        "- CANCEL_GAME: Admin wants to cancel an already-announced game\n"
        "- CONFIRM_GAME_SLOT: Admin wants to confirm an already-scheduled game for a specific "
        "start time and number of hours, regardless of how many players sign up\n"
        "- ADD_PLAYER: Admin wants to add a new regular player\n"
        "- ADD_ADMIN: Admin wants to add a new admin player\n"
        "- DEACTIVATE_PLAYER: Admin wants to deactivate/remove a player\n"
        "- REACTIVATE_PLAYER: Admin wants to reactivate a previously inactive player\n"
        "- UNKNOWN: Command not understood\n\n"
        "Respond with ONLY a JSON object (no markdown, no explanation):\n"
        '{{\n'
        '  "intent": "...",\n'
        '  "game_date": "YYYY-MM-DD or null",\n'
        '  "start_time": "display time e.g. 6:00 PM, or null",\n'
        '  "duration_hours": "integer or null",\n'
        '  "reason": "cancellation reason or null",\n'
        '  "email": "player email or null",\n'
        '  "name": "player name or null",\n'
        '  "is_admin": true/false/null,\n'
        '  "games": [{{"date": "YYYY-MM-DD", "startTime": "display time e.g. 9:00 AM, or null", "durationHours": "integer or null", "location": "venue name or null", "mapUrl": "map link URL or null", "costPerHour": "per-hour cost as a number, or null"}}]\n'
        '}}\n\n'
        "For SCHEDULE_GAMES: populate 'games' with each game's date. Report ONLY what the "
        "admin actually said about timing: set 'startTime' to a display-ready time string "
        "(e.g. '9:00 AM') if they gave one, otherwise null; set 'durationHours' to the integer "
        "number of hours if they gave one, otherwise null. Do NOT invent or default a time or "
        "duration that wasn't mentioned. Games can be on any day of the week.\n"
        "For each game's venue: set 'location' to the venue name if the admin named one "
        "(e.g. 'the YMCA', 'Central Court'), otherwise null; set 'mapUrl' to the map link "
        "if the admin gave a URL, otherwise null. Do NOT invent a venue or map link that "
        "wasn't mentioned.\n"
        "For each game's cost: set 'costPerHour' to the PER-HOUR rate as a plain number if "
        "the admin gave one (e.g. '€50 per hour' -> 50, 'court is 42.50/hr' -> 42.5), "
        "otherwise null. Only report a per-hour rate; if the admin gives a whole-game total "
        "rather than a per-hour rate, set costPerHour to null. Do NOT invent a cost.\n"
        "For NO_GAMES_THIS_WEEK: set games to [].\n"
        "For CANCEL_GAME: set game_date to the date being cancelled (YYYY-MM-DD). "
        "If you truly cannot determine the date, set game_date to null. "
        "If the admin gave a reason for cancelling, set 'reason' to a short, player-facing "
        "phrasing of it (e.g. 'the gym is closed for maintenance'), keeping their meaning; "
        "otherwise null. Do NOT invent a reason. For every other intent, set reason to null.\n"
        "For CONFIRM_GAME_SLOT: set game_date to the game's date (YYYY-MM-DD), 'start_time' "
        "to a display-ready time string (e.g. '6:00 PM') and 'duration_hours' to the integer "
        "number of hours. Report ONLY what the admin said; set any of them to null if not "
        "mentioned. For every other intent, set start_time and duration_hours to null.\n"
        "For ADD_ADMIN: set is_admin to true.\n"
        "For ADD_PLAYER: set is_admin to false.\n"
        "For DEACTIVATE_PLAYER / REACTIVATE_PLAYER: set email to the player's email address."
    )

    request_body = {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": 512,
        "system": system_prompt,
        "messages": [
            {"role": "user", "content": email_body},
        ],
    }

    try:
        response = client.invoke_model(
            modelId=config.bedrock_model_id,
            contentType="application/json",
            accept="application/json",
            body=json.dumps(request_body),
        )

        response_body = json.loads(response["body"].read())
        assistant_text = _extract_json(response_body["content"][0]["text"])
        result = json.loads(assistant_text)

        logger.info(f"Admin command parsed for {sender_email}: {result}")

        games = [
            {
                "date": g.get("date"),
                "startTime": g.get("startTime"),
                "durationHours": g.get("durationHours"),
                "location": g.get("location"),
                "mapUrl": g.get("mapUrl"),
                "costPerHour": g.get("costPerHour"),
            }
            for g in result.get("games", [])
        ]

        return {
            "intent": result.get("intent", "UNKNOWN"),
            "game_date": result.get("game_date"),
            "start_time": result.get("start_time"),
            "duration_hours": result.get("duration_hours"),
            "reason": result.get("reason"),
            "email": result.get("email"),
            "name": result.get("name"),
            "is_admin": result.get("is_admin"),
            "games": games,
        }

    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse Bedrock admin response as JSON: {e}")
        return {
            "intent": "UNKNOWN",
            "game_date": None,
            "start_time": None,
            "duration_hours": None,
            "reason": None,
            "email": None,
            "name": None,
            "is_admin": None,
            "games": [],
        }
    except Exception as e:
        logger.error(f"Error calling Bedrock for admin command: {e}", exc_info=True)
        return {
            "intent": "UNKNOWN",
            "game_date": None,
            "start_time": None,
            "duration_hours": None,
            "reason": None,
            "email": None,
            "name": None,
            "is_admin": None,
            "games": [],
        }
