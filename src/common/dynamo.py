import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

from common.config import load_config

logger = logging.getLogger(__name__)

# Entity tokens for the Games table partition key. The `pk` attribute holds a
# prefixed value so a key announces its entity type (game vs. week-status row)
# without tracing the sort key. The prefix is an internal storage detail: every
# other layer deals in bare ISO dates.
GAME_PREFIX = "GAME#"
WEEK_PREFIX = "WEEK#"


def game_pk(game_date: str) -> str:
    """Build the Games-table partition value for a game row from a bare ISO date."""
    return f"{GAME_PREFIX}{game_date}"


def week_pk(week_start: str) -> str:
    """Build the Games-table partition value for a week-status row from a bare ISO Monday."""
    return f"{WEEK_PREFIX}{week_start}"


def strip_pk(pk_value: str) -> str:
    """Return the bare ISO date from a prefixed partition value (GAME#/WEEK#)."""
    return pk_value.split("#", 1)[1]


def normalize_email(email: str) -> str:
    """Canonicalise an email address for use as an identity key.

    Emails are the primary key of the Players table and the map key of the
    roster; DynamoDB key lookups are exact-match and case-sensitive, so a
    player stored as 'Foo@Bar.com' would not match a reply whose From header
    reads 'foo@bar.com'. Lowercasing (and trimming) at every read/write of an
    email key keeps a person's identity stable regardless of the casing their
    mail client presents. Idempotent, so it is safe to apply redundantly.
    """
    return email.strip().lower()


def _now() -> str:
    """Current UTC time as an ISO 8601 string, used for createdAt/modifiedAt stamps."""
    return datetime.now(timezone.utc).isoformat()


_config = None
_dynamodb = None
_client = None


def _get_config():
    global _config
    if _config is None:
        _config = load_config()
    return _config


def _get_resource():
    global _dynamodb
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb")
    return _dynamodb


def _get_client():
    global _client
    if _client is None:
        _client = boto3.client("dynamodb")
    return _client


def get_active_players() -> list[dict[str, Any]]:
    """Scan Players table for active players (SK='true')."""
    config = _get_config()
    table = _get_resource().Table(config.players_table)

    response = table.scan(
        FilterExpression="active = :val",
        ExpressionAttributeValues={":val": "true"},
    )
    items = response.get("Items", [])

    # Handle pagination
    while "LastEvaluatedKey" in response:
        response = table.scan(
            FilterExpression="active = :val",
            ExpressionAttributeValues={":val": "true"},
            ExclusiveStartKey=response["LastEvaluatedKey"],
        )
        items.extend(response.get("Items", []))

    logger.info("Found %d active players", len(items))
    return [{"email": item["email"], "name": item.get("name")} for item in items]


def get_active_admins() -> list[dict[str, Any]]:
    """Scan Players table for active admin players."""
    config = _get_config()
    table = _get_resource().Table(config.players_table)

    response = table.scan(
        FilterExpression="active = :val AND isAdmin = :admin",
        ExpressionAttributeValues={":val": "true", ":admin": True},
    )
    items = response.get("Items", [])

    while "LastEvaluatedKey" in response:
        response = table.scan(
            FilterExpression="active = :val AND isAdmin = :admin",
            ExpressionAttributeValues={":val": "true", ":admin": True},
            ExclusiveStartKey=response["LastEvaluatedKey"],
        )
        items.extend(response.get("Items", []))

    logger.info(f"Found {len(items)} active admins")
    return [{"email": item["email"], "name": item.get("name")} for item in items]


def create_game(
    game_date: str,
    policy: dict[str, Any] | None = None,
    location: dict[str, Any] | None = None,
    confirm_at: str | None = None,
    hourly_rate: float | None = None,
) -> None:
    """Create a new game with status OPEN.

    The game's policy and location are stored as maps on the gameStatus item.
    When no policy is supplied, a default two-tier policy is seeded from
    configuration so the policy block is always present. Likewise, when no
    location is supplied, the configured default venue name and map URL are
    snapshotted onto the record so the game is always self-describing. Likewise,
    when no ``hourly_rate`` is supplied the configured default hourly cost is
    snapshotted so the game carries its own price; a €0 rate is stored verbatim
    (a free game), distinct from an absent one. The floored confirmation cutoff
    (``confirm_at``) is snapshotted alongside as the single authoritative display
    source for the game's RSVP deadline.

    No weekStatus row is written: the number of games in a week is computed from
    that week's live game rows (see ``count_games_in_week``), which is
    authoritative and correctly reflects cancellations.
    """
    config = _get_config()
    client = _get_client()
    now = _now()

    if policy is None:
        from common.policy import default_policy
        policy = default_policy(config)

    if location is None:
        location = {"name": config.default_game_location, "mapUrl": config.default_game_map_url}

    if hourly_rate is None:
        hourly_rate = config.default_game_hourly_cost

    game_status_item = {
        "pk": {"S": game_pk(game_date)},
        "sk": {"S": "gameStatus"},
        "status": {"S": "OPEN"},
        "policy": _to_ddb_attr(policy),
        "location": _to_ddb_attr(location),
        "hourlyRate": _to_ddb_attr(hourly_rate),
        "createdAt": {"S": now},
        "modifiedAt": {"S": now},
    }
    if confirm_at is not None:
        game_status_item["confirmAt"] = {"S": confirm_at}

    pk = game_pk(game_date)
    ts = {"createdAt": {"S": now}, "modifiedAt": {"S": now}}
    client.transact_write_items(TransactItems=[
        {"Put": {"TableName": config.games_table, "Item": game_status_item}},
        {
            "Put": {
                "TableName": config.games_table,
                "Item": {
                    "pk": {"S": pk},
                    "sk": {"S": "playerStatus#YES"},
                    "players": {"M": {}},
                    "guests": {"L": []},
                    **ts,
                },
            }
        },
        {
            "Put": {
                "TableName": config.games_table,
                "Item": {
                    "pk": {"S": pk},
                    "sk": {"S": "playerStatus#NO"},
                    "players": {"M": {}},
                    "guests": {"L": []},
                    **ts,
                },
            }
        },
        {
            "Put": {
                "TableName": config.games_table,
                "Item": {
                    "pk": {"S": pk},
                    "sk": {"S": "playerStatus#MAYBE"},
                    "players": {"M": {}},
                    "guests": {"L": []},
                    **ts,
                },
            }
        },
    ])
    logger.info("Created game for %s", game_date)


def count_games_in_week(week_start_date: str) -> int:
    """Count the live (non-cancelled) games scheduled in a week.

    Reads the seven dated game rows (Mon..Sun) for the week and counts those
    whose gameStatus exists and is not CANCELLED. This is authoritative — it
    always reflects cancellations — and needs no scan, GSI, or stored counter.
    """
    config = _get_config()
    table = _get_resource().Table(config.games_table)

    monday = date.fromisoformat(week_start_date)
    count = 0
    for offset in range(7):
        day = (monday + timedelta(days=offset)).isoformat()
        item = table.get_item(Key={"pk": game_pk(day), "sk": "gameStatus"}).get("Item")
        if item and item.get("status") != "CANCELLED":
            count += 1
    logger.info("Week %s has %d live game(s)", week_start_date, count)
    return count


def get_game_status(game_date: str) -> dict[str, Any] | None:
    """Get the gameStatus item for a given date."""
    config = _get_config()
    table = _get_resource().Table(config.games_table)

    response = table.get_item(
        Key={"pk": game_pk(game_date), "sk": "gameStatus"}
    )
    item = response.get("Item")
    if item:
        item["gameDate"] = strip_pk(item.pop("pk"))
        logger.info("Game %s status: %s", game_date, item.get("status"))
    else:
        logger.info("No game found for %s", game_date)
    return item


def get_roster(game_date: str) -> dict[str, dict[str, Any]]:
    """Query all playerStatus# items for a game date.

    Returns: {
        "YES": {"players": {email: {"name": str}}, "guests": [guest_obj]},
        "NO":  {"players": {...}, "guests": [...]},
        "MAYBE": {"players": {...}, "guests": [...]},
    }
    """
    config = _get_config()
    table = _get_resource().Table(config.games_table)

    response = table.query(
        KeyConditionExpression=(
            Key("pk").eq(game_pk(game_date))
            & Key("sk").begins_with("playerStatus#")
        )
    )

    roster: dict[str, dict[str, Any]] = {
        "YES": {"players": {}, "guests": []},
        "NO": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    }
    for item in response.get("Items", []):
        status = item["sk"].split("#", 1)[1]
        roster[status]["players"] = {
            email: {"name": data.get("name")}
            for email, data in item.get("players", {}).items()
        }
        roster[status]["guests"] = list(item.get("guests", []))

    logger.info(
        f"Roster for {game_date}: YES={len(roster['YES']['players'])} players "
        f"+ {len(roster['YES']['guests'])} guests"
    )
    return roster


def update_player_response(
    game_date: str,
    email: str,
    new_status: str,
    name: str | None = None,
    old_status: str | None = None,
) -> None:
    """Update a player's response status.

    If old_status is provided, uses TransactWriteItems to atomically remove
    from old status and add to new status. Otherwise, just sets on new status.
    """
    email = normalize_email(email)
    config = _get_config()
    client = _get_client()
    now = _now()

    player_value = {"M": {"name": {"S": name or ""}}}
    new_sk = f"playerStatus#{new_status}"

    if old_status and old_status != new_status:
        old_sk = f"playerStatus#{old_status}"
        client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": config.games_table,
                        "Key": {
                            "pk": {"S": game_pk(game_date)},
                            "sk": {"S": old_sk},
                        },
                        "UpdateExpression": "REMOVE players.#email SET modifiedAt = :now",
                        "ExpressionAttributeNames": {"#email": email},
                        "ExpressionAttributeValues": {":now": {"S": now}},
                    }
                },
                {
                    "Update": {
                        "TableName": config.games_table,
                        "Key": {
                            "pk": {"S": game_pk(game_date)},
                            "sk": {"S": new_sk},
                        },
                        "UpdateExpression": "SET players.#email = :val, modifiedAt = :now",
                        "ExpressionAttributeNames": {"#email": email},
                        "ExpressionAttributeValues": {":val": player_value, ":now": {"S": now}},
                    }
                },
            ]
        )
        logger.info(f"Moved {email} from {old_status} to {new_status} for game {game_date}")
    else:
        client.update_item(
            TableName=config.games_table,
            Key={
                "pk": {"S": game_pk(game_date)},
                "sk": {"S": new_sk},
            },
            UpdateExpression="SET players.#email = :val, modifiedAt = :now",
            ExpressionAttributeNames={"#email": email},
            ExpressionAttributeValues={":val": player_value, ":now": {"S": now}},
        )
        logger.info(f"Set {email} to {new_status} for game {game_date}")


def update_game_status(game_date: str, status: str) -> None:
    """Update the gameStatus item's status field."""
    config = _get_config()
    table = _get_resource().Table(config.games_table)

    table.update_item(
        Key={"pk": game_pk(game_date), "sk": "gameStatus"},
        UpdateExpression="SET #status = :val, modifiedAt = :now",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":val": status, ":now": _now()},
    )
    logger.info("Updated game %s status to %s", game_date, status)


def freeze_game_schedule(game_date: str, start_time: str, duration_hours: int) -> None:
    """Persist the resolved start time and duration onto the gameStatus item.

    Called at the confirmation step so the time players are told can never be
    contradicted by later roster changes.
    """
    config = _get_config()
    table = _get_resource().Table(config.games_table)

    table.update_item(
        Key={"pk": game_pk(game_date), "sk": "gameStatus"},
        UpdateExpression=(
            "SET confirmedStartTime = :st, confirmedDurationHours = :dur, modifiedAt = :now"
        ),
        ExpressionAttributeValues={":st": start_time, ":dur": duration_hours, ":now": _now()},
    )
    logger.info("Froze schedule for %s: %s, %dh", game_date, start_time, duration_hours)


def set_admin_confirmed_slot(game_date: str, policy: dict[str, Any]) -> bool:
    """Replace the game's policy with an admin-chosen fixed slot and mark it admin-confirmed.

    The confirm step reads the policy live, so the slot takes effect there; the
    adminConfirmed flag tells it to skip the minPlayers cancellation and widen the
    confirmation audience. Repeated calls simply overwrite (last one wins).

    The write is conditional on the game still being OPEN and not yet frozen by
    the confirm step, so an admin email racing the confirm Lambda (or a cancel)
    can't leave the policy contradicting what players were told. Returns False
    when that condition fails and nothing was written.
    """
    config = _get_config()
    table = _get_resource().Table(config.games_table)

    try:
        table.update_item(
            Key={"pk": game_pk(game_date), "sk": "gameStatus"},
            UpdateExpression="SET policy = :policy, adminConfirmed = :true, modifiedAt = :now",
            ConditionExpression="#s = :open AND attribute_not_exists(confirmedStartTime)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":policy": policy, ":true": True, ":open": "OPEN", ":now": _now(),
            },
        )
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        logger.info(f"Admin-confirmed slot for {game_date} refused: game no longer open or already confirmed")
        return False
    logger.info(f"Set admin-confirmed slot for {game_date}: {policy['longGame']}")
    return True


def get_pending_players(game_date: str) -> list[dict[str, Any]]:
    """Get active players who haven't responded to the game."""
    active_players = get_active_players()
    roster = get_roster(game_date)

    responded_emails: set[str] = set()
    for status_data in roster.values():
        responded_emails.update(status_data["players"].keys())

    pending = [p for p in active_players if p["email"] not in responded_emails]
    logger.info("Found %d pending players for game %s", len(pending), game_date)
    return pending


def get_player_name(email: str) -> str | None:
    """Get the name of an active player from the Players table."""
    email = normalize_email(email)
    config = _get_config()
    table = _get_resource().Table(config.players_table)

    response = table.get_item(Key={"email": email, "active": "true"})
    item = response.get("Item")
    if item:
        return item.get("name") or None
    return None


def _guest_to_ddb(g: dict[str, Any]) -> dict[str, Any]:
    """Convert a guest object dict to DynamoDB wire format."""
    return {"M": {
        "pk": {"S": g["pk"]},
        "sk": {"S": g["sk"]},
        "name": {"S": g["name"]},
        "sponsorEmail": {"S": g["sponsorEmail"]},
        "sponsorName": {"S": g["sponsorName"]},
    }}


def create_guest_entry(
    game_date: str,
    guest_name: str,
    sponsor_email: str,
    sponsor_name: str,
    contact_email: str | None = None,
) -> dict[str, Any]:
    """Create a guest entry in the Players table.

    Returns the guest object {pk, sk, name, sponsorEmail, sponsorName}
    to be stored in the Games table guests list.
    """
    sponsor_email = normalize_email(sponsor_email)
    contact_email = normalize_email(contact_email) if contact_email else None
    config = _get_config()
    table = _get_resource().Table(config.players_table)

    if contact_email:
        pk = contact_email
        sk = "guest#active"
    else:
        pk = sponsor_email
        sk = f"guest#active#{guest_name}"

    now = _now()
    table.put_item(Item={
        "email": pk,
        "active": sk,
        "name": guest_name,
        "sponsorEmail": sponsor_email,
        "gameDate": game_date,
        "createdAt": now,
        "modifiedAt": now,
    })

    guest_obj = {
        "pk": pk,
        "sk": sk,
        "name": guest_name,
        "sponsorEmail": sponsor_email,
        "sponsorName": sponsor_name,
    }
    logger.info(f"Created guest entry for {guest_name} (sponsor: {sponsor_email})")
    return guest_obj


def delete_guest_entries(guest_objects: list[dict[str, Any]]) -> None:
    """Delete guest entries from the Players table by their pk/sk pairs."""
    config = _get_config()
    table = _get_resource().Table(config.players_table)

    for guest in guest_objects:
        table.delete_item(Key={"email": guest["pk"], "active": guest["sk"]})
        logger.info(f"Deleted guest entry pk={guest['pk']} sk={guest['sk']}")


def add_guests_to_game_status(
    game_date: str,
    status: str,
    guests: list[dict[str, Any]],
) -> None:
    """Append guest objects to the guests list on a playerStatus item."""
    if not guests:
        return

    config = _get_config()
    client = _get_client()

    guest_list = [_guest_to_ddb(g) for g in guests]

    client.update_item(
        TableName=config.games_table,
        Key={"pk": {"S": game_pk(game_date)}, "sk": {"S": f"playerStatus#{status}"}},
        UpdateExpression=(
            "SET #guests = list_append(if_not_exists(#guests, :empty), :new), "
            "modifiedAt = :now"
        ),
        ExpressionAttributeNames={"#guests": "guests"},
        ExpressionAttributeValues={
            ":new": {"L": guest_list},
            ":empty": {"L": []},
            ":now": {"S": _now()},
        },
    )
    logger.info(f"Added {len(guests)} guest(s) to playerStatus#{status} for {game_date}")


def remove_sponsor_guests_from_status(
    game_date: str,
    status: str,
    sponsor_email: str,
) -> list[dict[str, Any]]:
    """Remove and return all guest objects for a sponsor from a playerStatus item.

    Reads the current guests list, filters out the sponsor's guests,
    writes back the remaining list, and returns the removed guest objects.
    """
    sponsor_email = normalize_email(sponsor_email)
    config = _get_config()
    table = _get_resource().Table(config.games_table)
    client = _get_client()

    response = table.get_item(
        Key={"pk": game_pk(game_date), "sk": f"playerStatus#{status}"}
    )
    item = response.get("Item", {})
    all_guests: list[dict[str, Any]] = list(item.get("guests", []))

    sponsor_guests = [g for g in all_guests if g.get("sponsorEmail") == sponsor_email]
    remaining = [g for g in all_guests if g.get("sponsorEmail") != sponsor_email]

    remaining_ddb = [_guest_to_ddb(g) for g in remaining]

    client.update_item(
        TableName=config.games_table,
        Key={"pk": {"S": game_pk(game_date)}, "sk": {"S": f"playerStatus#{status}"}},
        UpdateExpression="SET #guests = :remaining, modifiedAt = :now",
        ExpressionAttributeNames={"#guests": "guests"},
        ExpressionAttributeValues={":remaining": {"L": remaining_ddb}, ":now": {"S": _now()}},
    )
    logger.info(
        f"Removed {len(sponsor_guests)} guest(s) for {sponsor_email} "
        f"from playerStatus#{status} for {game_date}"
    )
    return sponsor_guests


def move_confirmed_guests(
    game_date: str,
    sponsor_email: str,
    confirmed_names: list[str],
) -> None:
    """Move named guests from playerStatus#NO to playerStatus#YES.

    Only guests matching confirmed_names (by name) and sponsorEmail are moved.
    Remaining guests stay in NO.
    """
    sponsor_email = normalize_email(sponsor_email)
    config = _get_config()
    table = _get_resource().Table(config.games_table)
    client = _get_client()

    response = table.get_item(
        Key={"pk": game_pk(game_date), "sk": "playerStatus#NO"}
    )
    item = response.get("Item", {})
    no_guests: list[dict[str, Any]] = list(item.get("guests", []))

    confirmed_set = set(confirmed_names)
    to_move = [
        g for g in no_guests
        if g.get("sponsorEmail") == sponsor_email and g.get("name") in confirmed_set
    ]
    remaining_no = [g for g in no_guests if g not in to_move]

    if not to_move:
        logger.info(f"No matching guests to move for {sponsor_email}, names={confirmed_names}")
        return

    remaining_ddb = [_guest_to_ddb(g) for g in remaining_no]
    to_move_ddb = [_guest_to_ddb(g) for g in to_move]

    now = _now()
    client.transact_write_items(TransactItems=[
        {
            "Update": {
                "TableName": config.games_table,
                "Key": {"pk": {"S": game_pk(game_date)}, "sk": {"S": "playerStatus#NO"}},
                "UpdateExpression": "SET #guests = :remaining, modifiedAt = :now",
                "ExpressionAttributeNames": {"#guests": "guests"},
                "ExpressionAttributeValues": {":remaining": {"L": remaining_ddb}, ":now": {"S": now}},
            }
        },
        {
            "Update": {
                "TableName": config.games_table,
                "Key": {"pk": {"S": game_pk(game_date)}, "sk": {"S": "playerStatus#YES"}},
                "UpdateExpression": (
                    "SET #guests = list_append(if_not_exists(#guests, :empty), :moving), "
                    "modifiedAt = :now"
                ),
                "ExpressionAttributeNames": {"#guests": "guests"},
                "ExpressionAttributeValues": {
                    ":moving": {"L": to_move_ddb},
                    ":empty": {"L": []},
                    ":now": {"S": now},
                },
            }
        },
    ])
    logger.info(f"Moved {len(to_move)} guest(s) from NO to YES for {sponsor_email}")


def add_player(email: str, name: str, is_admin: bool = False) -> None:
    """Add a new active player to the Players table."""
    email = normalize_email(email)
    config = _get_config()
    table = _get_resource().Table(config.players_table)

    now = _now()
    table.put_item(
        Item={
            "email": email,
            "active": "true",
            "name": name,
            "isAdmin": is_admin,
            "createdAt": now,
            "modifiedAt": now,
        },
        ConditionExpression="attribute_not_exists(email)",
    )
    logger.info(f"Added player {email} (name={name}, isAdmin={is_admin})")


def is_admin(email: str) -> bool:
    """Return True if the email belongs to an active admin player."""
    email = normalize_email(email)
    config = _get_config()
    table = _get_resource().Table(config.players_table)

    response = table.get_item(Key={"email": email, "active": "true"})
    item = response.get("Item")
    if not item:
        return False
    return bool(item.get("isAdmin", False))



def _to_ddb_attr(value: Any) -> dict[str, Any]:
    """Convert a Python value to DynamoDB wire format for use in transact_write_items."""
    if isinstance(value, bool):
        return {"BOOL": value}
    elif isinstance(value, str):
        return {"S": value}
    elif isinstance(value, (int, float)):
        return {"N": str(value)}
    elif value is None:
        return {"NULL": True}
    elif isinstance(value, list):
        return {"L": [_to_ddb_attr(v) for v in value]}
    elif isinstance(value, dict):
        return {"M": {k: _to_ddb_attr(v) for k, v in value.items()}}
    else:
        return {"S": str(value)}


def deactivate_player(email: str) -> None:
    """Move a player from active to inactive, preserving all attributes."""
    email = normalize_email(email)
    config = _get_config()
    table = _get_resource().Table(config.players_table)
    client = _get_client()

    response = table.get_item(Key={"email": email, "active": "true"})
    item = response.get("Item")
    if not item:
        raise ValueError(f"No active player found for {email}")

    now = _now()
    inactive_item = {k: v for k, v in item.items()}
    inactive_item["active"] = "false"
    inactive_item.setdefault("createdAt", now)
    inactive_item["modifiedAt"] = now

    client.transact_write_items(TransactItems=[
        {
            "Delete": {
                "TableName": config.players_table,
                "Key": {
                    "email": {"S": email},
                    "active": {"S": "true"},
                },
            }
        },
        {
            "Put": {
                "TableName": config.players_table,
                "Item": {k: _to_ddb_attr(v) for k, v in inactive_item.items()},
            }
        },
    ])
    logger.info(f"Deactivated player {email}")


def reactivate_player(email: str) -> None:
    """Move a player from inactive to active, preserving all attributes."""
    email = normalize_email(email)
    config = _get_config()
    table = _get_resource().Table(config.players_table)
    client = _get_client()

    response = table.get_item(Key={"email": email, "active": "false"})
    item = response.get("Item")
    if not item:
        raise ValueError(f"No inactive player found for {email}")

    now = _now()
    active_item = {k: v for k, v in item.items()}
    active_item["active"] = "true"
    active_item.setdefault("createdAt", now)
    active_item["modifiedAt"] = now

    client.transact_write_items(TransactItems=[
        {
            "Delete": {
                "TableName": config.players_table,
                "Key": {
                    "email": {"S": email},
                    "active": {"S": "false"},
                },
            }
        },
        {
            "Put": {
                "TableName": config.players_table,
                "Item": {k: _to_ddb_attr(v) for k, v in active_item.items()},
            }
        },
    ])
    logger.info(f"Reactivated player {email}")


def increment_rate_limit_count(email: str, week_start: str) -> int:
    """Atomically increment and return a sender's processed-email count for a week.

    The counter lives in the Players table as a per-sender, per-week item keyed
    by ``(email, active="ratelimit#<week_start>")``. That sort value is invisible
    to roster/admin scans and role resolution, which filter on ``"true"`` /
    ``"guest#active"``. A single ``ADD count :one`` with ``UPDATED_NEW`` increments
    and returns the new value in one round trip, so concurrent inbound emails can
    never both slip past the cap. An ``expiresAt`` epoch is stamped once so
    DynamoDB TTL self-deletes the stale weekly row.
    """
    email = normalize_email(email)
    config = _get_config()
    table = _get_resource().Table(config.players_table)

    week_start_dt = datetime.fromisoformat(week_start).replace(tzinfo=timezone.utc)
    expires_at = int((week_start_dt + timedelta(days=8)).timestamp())

    now = _now()
    response = table.update_item(
        Key={"email": email, "active": f"ratelimit#{week_start}"},
        UpdateExpression=(
            "SET expiresAt = if_not_exists(expiresAt, :exp), "
            "createdAt = if_not_exists(createdAt, :now), modifiedAt = :now "
            "ADD #count :one"
        ),
        ExpressionAttributeNames={"#count": "count"},
        ExpressionAttributeValues={":one": 1, ":exp": expires_at, ":now": now},
        ReturnValues="UPDATED_NEW",
    )
    new_count = int(response["Attributes"]["count"])
    logger.info(f"Rate-limit count for {email} (week {week_start}): {new_count}")
    return new_count


def get_sender_role(email: str) -> str:
    """Return 'player', 'guest', or 'unknown' for the given email address.

    - 'player'  — active registered player (active='true')
    - 'guest'   — confirmed guest with their own contact email (active='guest#active')
    - 'unknown' — not found in either form (incl. deactivated players)
    """
    email = normalize_email(email)
    config = _get_config()
    table = _get_resource().Table(config.players_table)

    if table.get_item(Key={"email": email, "active": "true"}).get("Item"):
        return "player"
    if table.get_item(Key={"email": email, "active": "guest#active"}).get("Item"):
        return "guest"
    return "unknown"


def remove_guest_from_status(game_date: str, status: str, guest_pk: str) -> dict[str, Any] | None:
    """Remove a single guest by pk from a playerStatus guests list.

    Returns the removed guest object, or None if the guest was not found.
    """
    config = _get_config()
    table = _get_resource().Table(config.games_table)
    client = _get_client()

    response = table.get_item(
        Key={"pk": game_pk(game_date), "sk": f"playerStatus#{status}"}
    )
    item = response.get("Item", {})
    all_guests: list[dict[str, Any]] = list(item.get("guests", []))

    target = next((g for g in all_guests if g.get("pk") == guest_pk), None)
    if target is None:
        return None

    remaining = [g for g in all_guests if g.get("pk") != guest_pk]
    remaining_ddb = [_guest_to_ddb(g) for g in remaining]

    client.update_item(
        TableName=config.games_table,
        Key={"pk": {"S": game_pk(game_date)}, "sk": {"S": f"playerStatus#{status}"}},
        UpdateExpression="SET #guests = :remaining, modifiedAt = :now",
        ExpressionAttributeNames={"#guests": "guests"},
        ExpressionAttributeValues={":remaining": {"L": remaining_ddb}, ":now": {"S": _now()}},
    )
    logger.info(f"Removed guest pk={guest_pk} from playerStatus#{status} for {game_date}")
    return target


def get_week_status(week_start_date: str) -> dict[str, Any] | None:
    """Get the weekStatus item for a given Monday date (YYYY-MM-DD)."""
    config = _get_config()
    table = _get_resource().Table(config.games_table)
    response = table.get_item(Key={"pk": week_pk(week_start_date), "sk": "weekStatus"})
    item = response.get("Item")
    if item:
        item["weekStartDate"] = strip_pk(item.pop("pk"))
    return item


def set_week_no_game(week_start_date: str, reason: str) -> None:
    """Record a week's no-game decision (reason: 'no_response' or 'admin_declined').

    This is the only fact the slim week row persists — it is not derivable from
    game rows and keeps the Tuesday cutoff idempotent.
    """
    config = _get_config()
    table = _get_resource().Table(config.games_table)
    table.update_item(
        Key={"pk": week_pk(week_start_date), "sk": "weekStatus"},
        UpdateExpression=(
            "SET #reason = :reason, "
            "createdAt = if_not_exists(createdAt, :now), modifiedAt = :now"
        ),
        ExpressionAttributeNames={"#reason": "reason"},
        ExpressionAttributeValues={":reason": reason, ":now": _now()},
    )
    logger.info(f"Week {week_start_date} marked no-game: {reason}")


def get_open_games() -> list[dict[str, Any]]:
    """Scan the Games table for all currently OPEN gameStatus items."""
    config = _get_config()
    table = _get_resource().Table(config.games_table)

    response = table.scan(
        FilterExpression="sk = :sk AND #status = :open",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":sk": "gameStatus", ":open": "OPEN"},
    )
    items = response.get("Items", [])
    while "LastEvaluatedKey" in response:
        response = table.scan(
            FilterExpression="sk = :sk AND #status = :open",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":sk": "gameStatus", ":open": "OPEN"},
            ExclusiveStartKey=response["LastEvaluatedKey"],
        )
        items.extend(response.get("Items", []))
    for item in items:
        item["gameDate"] = strip_pk(item.pop("pk"))
    logger.info(f"Found {len(items)} open game(s)")
    return items


def pre_cancel_game(game_date: str) -> None:
    """Write a CANCELLED gameStatus record for a date before the game is announced.

    Used by admin-processor for advance cancellation. The record will prevent
    announcement-sender from creating an OPEN game on Monday.
    """
    config = _get_config()
    table = _get_resource().Table(config.games_table)
    now = _now()

    table.put_item(Item={
        "pk": game_pk(game_date),
        "sk": "gameStatus",
        "status": "CANCELLED",
        "createdAt": now,
        "modifiedAt": now,
    })
    logger.info(f"Pre-cancelled game for {game_date}")
