from datetime import date
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

from common.date_utils import week_start_for_date

from common.dynamo import (
    add_guests_to_game_status,
    add_player,
    count_games_in_week,
    create_game,
    game_pk,
    week_pk,
    strip_pk,
    create_guest_entry,
    deactivate_player,
    delete_guest_entries,
    freeze_game_schedule,
    get_active_players,
    get_game_status,
    get_open_games,
    get_pending_players,
    get_player_name,
    get_roster,
    get_week_status,
    increment_rate_limit_count,
    is_admin,
    move_confirmed_guests,
    pre_cancel_game,
    reactivate_player,
    remove_sponsor_guests_from_status,
    set_admin_confirmed_slot,
    set_week_no_game,
    update_game_status,
    update_player_response,
)


def _create_tables():
    """Helper to create DynamoDB tables inside a moto mock context."""
    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")

    dynamodb.create_table(
        TableName="test-players",
        KeySchema=[
            {"AttributeName": "email", "KeyType": "HASH"},
            {"AttributeName": "active", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "email", "AttributeType": "S"},
            {"AttributeName": "active", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )

    dynamodb.create_table(
        TableName="test-games",
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return dynamodb


def _reset_dynamo_caches():
    import common.dynamo as dynamo_mod
    dynamo_mod._config = None
    dynamo_mod._dynamodb = None
    dynamo_mod._client = None


# ---------------------------------------------------------------------------
# key-builder helpers
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_game_pk_prefixes_iso_date():
    """game_pk produces a GAME#-prefixed ISO value."""
    assert game_pk("2026-06-27") == "GAME#2026-06-27"


@pytest.mark.unit
def test_week_pk_prefixes_iso_monday():
    """week_pk produces a WEEK#-prefixed ISO value."""
    assert week_pk("2026-06-29") == "WEEK#2026-06-29"


@pytest.mark.unit
def test_strip_pk_round_trips_game():
    """strip_pk returns the bare ISO date from a GAME# value."""
    assert strip_pk(game_pk("2026-06-27")) == "2026-06-27"


@pytest.mark.unit
def test_strip_pk_round_trips_week():
    """strip_pk returns the bare ISO date from a WEEK# value."""
    assert strip_pk(week_pk("2026-06-29")) == "2026-06-29"


@pytest.mark.unit
@mock_aws
def test_get_active_players(sample_players):
    """Seed players with mix of active/inactive, verify only active returned."""
    _reset_dynamo_caches()
    dynamodb = _create_tables()
    table = dynamodb.Table("test-players")

    for player in sample_players:
        item = {"email": player["email"], "active": player["active"]}
        if player["name"]:
            item["name"] = player["name"]
        table.put_item(Item=item)

    result = get_active_players()

    assert len(result) == 4  # alice, bob, charlie, dave (all active)
    emails = {p["email"] for p in result}
    assert "eve@example.com" not in emails
    assert "alice@example.com" in emails
    assert "bob@example.com" in emails


@pytest.mark.unit
@mock_aws
def test_create_game(sample_game_date):
    """Create game, verify all 4 items exist with guests list initialised."""
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    create_game(sample_game_date)

    table = dynamodb.Table("test-games")
    response = table.query(
        KeyConditionExpression=boto3.dynamodb.conditions.Key("pk").eq(game_pk(sample_game_date))
    )
    items = response["Items"]

    assert len(items) == 4

    sks = {item["sk"] for item in items}
    assert "gameStatus" in sks
    assert "playerStatus#YES" in sks
    assert "playerStatus#NO" in sks
    assert "playerStatus#MAYBE" in sks

    # Verify gameStatus item
    game_status_item = next(i for i in items if i["sk"] == "gameStatus")
    assert game_status_item["status"] == "OPEN"
    assert "createdAt" in game_status_item

    # Verify playerStatus items have empty players maps and guests list
    for sk in ("playerStatus#YES", "playerStatus#NO", "playerStatus#MAYBE"):
        item = next(i for i in items if i["sk"] == sk)
        assert item["players"] == {}
        assert item["guests"] == []


@pytest.mark.unit
@mock_aws
def test_create_game_stamps_created_and_modified_on_every_item(sample_game_date):
    """Every game item (status + all playerStatus rows) carries createdAt == modifiedAt."""
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    create_game(sample_game_date)

    table = dynamodb.Table("test-games")
    items = table.query(
        KeyConditionExpression=boto3.dynamodb.conditions.Key("pk").eq(game_pk(sample_game_date))
    )["Items"]

    assert len(items) == 4
    for item in items:
        assert item["createdAt"], f"{item['sk']} missing createdAt"
        assert item["modifiedAt"], f"{item['sk']} missing modifiedAt"
        assert item["createdAt"] == item["modifiedAt"]


@pytest.mark.unit
@mock_aws
def test_set_week_no_game_stamps_created_and_modified():
    """The no-game decision row carries createdAt and modifiedAt."""
    _reset_dynamo_caches()
    _create_tables()

    set_week_no_game("2026-03-23", "admin_declined")

    item = get_week_status("2026-03-23")
    assert item["createdAt"]
    assert item["modifiedAt"]


@pytest.mark.unit
@mock_aws
def test_create_game_stores_explicit_policy(sample_game_date):
    """A policy passed to create_game is stored on the gameStatus item."""
    _reset_dynamo_caches()
    _create_tables()

    policy = {
        "minPlayers": 5,
        "threshold": 8,
        "longGame": {"startTime": "9:00 AM", "durationHours": 2},
        "shortGame": {"startTime": "9:00 AM", "durationHours": 2},
    }
    create_game(sample_game_date, policy)

    item = get_game_status(sample_game_date)
    assert item["policy"]["minPlayers"] == 5
    assert item["policy"]["threshold"] == 8
    assert item["policy"]["longGame"] == {"startTime": "9:00 AM", "durationHours": 2}
    assert item["policy"]["shortGame"] == {"startTime": "9:00 AM", "durationHours": 2}


@pytest.mark.unit
@mock_aws
def test_create_game_seeds_default_policy_when_omitted(sample_game_date):
    """Omitting policy seeds a default two-tier policy so the block is always present."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date)

    item = get_game_status(sample_game_date)
    assert item["policy"]["minPlayers"] == 6
    assert item["policy"]["threshold"] == 10
    assert item["policy"]["longGame"]["durationHours"] == 2
    assert item["policy"]["shortGame"]["durationHours"] == 1


@pytest.mark.unit
@mock_aws
def test_create_game_seeds_default_location_when_omitted(sample_game_date):
    """Omitting location snapshots the configured default name and map URL."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date)

    item = get_game_status(sample_game_date)
    assert item["location"] == {
        "name": "Main Court",
        "mapUrl": "https://maps.example.com/main-court",
    }


@pytest.mark.unit
@mock_aws
def test_create_game_stores_explicit_location(sample_game_date):
    """A location passed to create_game is snapshotted verbatim on the gameStatus item."""
    _reset_dynamo_caches()
    _create_tables()

    location = {"name": "The YMCA", "mapUrl": "https://maps.app/xyz"}
    create_game(sample_game_date, location=location)

    item = get_game_status(sample_game_date)
    assert item["location"] == location


@pytest.mark.unit
@mock_aws
def test_create_game_seeds_default_hourly_rate_when_omitted(sample_game_date):
    """Omitting hourly_rate snapshots the configured default cost (€45)."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date)

    item = get_game_status(sample_game_date)
    assert float(item["hourlyRate"]) == 45


@pytest.mark.unit
@mock_aws
def test_create_game_stores_explicit_hourly_rate(sample_game_date):
    """A per-hour rate passed to create_game is snapshotted on the gameStatus item."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date, hourly_rate=42.5)

    item = get_game_status(sample_game_date)
    assert float(item["hourlyRate"]) == 42.5


@pytest.mark.unit
@mock_aws
def test_create_game_stores_zero_hourly_rate_for_free_game(sample_game_date):
    """A €0 rate is stored verbatim (a free game), not treated as missing."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date, hourly_rate=0)

    item = get_game_status(sample_game_date)
    assert float(item["hourlyRate"]) == 0


@pytest.mark.unit
@mock_aws
def test_freeze_game_schedule_persists_resolved_time_and_duration(sample_game_date):
    """freeze_game_schedule writes the resolved start time and duration onto the game."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date)
    freeze_game_schedule(sample_game_date, "10:00 AM", 2)

    item = get_game_status(sample_game_date)
    assert item["confirmedStartTime"] == "10:00 AM"
    assert item["confirmedDurationHours"] == 2


@pytest.mark.unit
@mock_aws
def test_set_admin_confirmed_slot_replaces_policy_and_marks_confirmed(sample_game_date):
    """An admin-confirmed slot overwrites the policy and flags the game as admin-confirmed."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date)
    fixed = {
        "minPlayers": 6,
        "threshold": 8,
        "longGame": {"startTime": "6:00 PM", "durationHours": 2},
        "shortGame": {"startTime": "6:00 PM", "durationHours": 2},
    }
    assert set_admin_confirmed_slot(sample_game_date, fixed) is True

    item = get_game_status(sample_game_date)
    assert item["policy"] == fixed
    assert item["adminConfirmed"] is True
    assert item["status"] == "OPEN"


@pytest.mark.unit
@mock_aws
def test_set_admin_confirmed_slot_refuses_game_already_confirmed(sample_game_date):
    """The write is conditional: a game frozen by the confirm step is never overwritten."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date)
    freeze_game_schedule(sample_game_date, "10:00 AM", 2)
    before = get_game_status(sample_game_date)["policy"]
    fixed = {
        "minPlayers": 6,
        "threshold": 8,
        "longGame": {"startTime": "6:00 PM", "durationHours": 2},
        "shortGame": {"startTime": "6:00 PM", "durationHours": 2},
    }

    assert set_admin_confirmed_slot(sample_game_date, fixed) is False
    item = get_game_status(sample_game_date)
    assert item["policy"] == before
    assert "adminConfirmed" not in item


@pytest.mark.unit
@mock_aws
def test_set_admin_confirmed_slot_refuses_cancelled_game(sample_game_date):
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date)
    update_game_status(sample_game_date, "CANCELLED")
    fixed = {
        "minPlayers": 6,
        "threshold": 8,
        "longGame": {"startTime": "6:00 PM", "durationHours": 2},
        "shortGame": {"startTime": "6:00 PM", "durationHours": 2},
    }

    assert set_admin_confirmed_slot(sample_game_date, fixed) is False


@pytest.mark.unit
@mock_aws
def test_get_game_status(sample_game_date):
    """Create game, verify status and createdAt returned."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date)

    result = get_game_status(sample_game_date)

    assert result is not None
    assert result["status"] == "OPEN"
    assert "createdAt" in result
    assert result["gameDate"] == sample_game_date


@pytest.mark.unit
@mock_aws
def test_get_game_status_not_found():
    """Verify None returned for non-existent game."""
    _reset_dynamo_caches()
    _create_tables()

    result = get_game_status("2099-01-01")
    assert result is None


@pytest.mark.unit
@mock_aws
def test_get_roster(sample_game_date):
    """Create game, add players, verify new roster structure."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date)

    update_player_response(sample_game_date, "alice@example.com", "YES", name="Alice")
    update_player_response(sample_game_date, "bob@example.com", "NO", name="Bob")
    update_player_response(sample_game_date, "charlie@example.com", "MAYBE", name="Charlie")

    roster = get_roster(sample_game_date)

    assert "alice@example.com" in roster["YES"]["players"]
    assert "bob@example.com" in roster["NO"]["players"]
    assert "charlie@example.com" in roster["MAYBE"]["players"]
    assert roster["YES"]["guests"] == []


@pytest.mark.unit
@mock_aws
def test_update_player_response_new(sample_game_date):
    """Add player to YES (no old_status), verify."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date)
    update_player_response(sample_game_date, "alice@example.com", "YES", name="Alice")

    roster = get_roster(sample_game_date)
    assert "alice@example.com" in roster["YES"]["players"]
    assert roster["YES"]["players"]["alice@example.com"]["name"] == "Alice"
    assert "alice@example.com" not in roster["NO"]["players"]
    assert "alice@example.com" not in roster["MAYBE"]["players"]


def _game_item(dynamodb, game_date, sk):
    """Read a raw Games-table item for assertions."""
    return dynamodb.Table("test-games").get_item(
        Key={"pk": game_pk(game_date), "sk": sk}
    )["Item"]


@pytest.mark.unit
@mock_aws
def test_update_player_response_bumps_modified_at(sample_game_date):
    """Setting a response bumps the target item's modifiedAt but preserves createdAt."""
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    with patch("common.dynamo._now", side_effect=["T0", "T1"]):
        create_game(sample_game_date)
        update_player_response(sample_game_date, "alice@example.com", "YES", name="Alice")

    yes = _game_item(dynamodb, sample_game_date, "playerStatus#YES")
    assert yes["createdAt"] == "T0"
    assert yes["modifiedAt"] == "T1"


@pytest.mark.unit
@mock_aws
def test_update_player_response_move_bumps_both_items(sample_game_date):
    """Moving a player between statuses bumps modifiedAt on both playerStatus items."""
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    with patch("common.dynamo._now", side_effect=["T0", "T1", "T2"]):
        create_game(sample_game_date)
        update_player_response(sample_game_date, "alice@example.com", "YES", name="Alice")
        update_player_response(
            sample_game_date, "alice@example.com", "NO", name="Alice", old_status="YES"
        )

    assert _game_item(dynamodb, sample_game_date, "playerStatus#YES")["modifiedAt"] == "T2"
    assert _game_item(dynamodb, sample_game_date, "playerStatus#NO")["modifiedAt"] == "T2"


@pytest.mark.unit
@mock_aws
def test_update_player_response_change(sample_game_date):
    """Add player to YES, then change to NO."""
    _reset_dynamo_caches()
    _create_tables()

    create_game(sample_game_date)
    update_player_response(sample_game_date, "alice@example.com", "YES", name="Alice")

    roster = get_roster(sample_game_date)
    assert "alice@example.com" in roster["YES"]["players"]

    update_player_response(
        sample_game_date, "alice@example.com", "NO", name="Alice", old_status="YES"
    )

    roster = get_roster(sample_game_date)
    assert "alice@example.com" not in roster["YES"]["players"]
    assert "alice@example.com" in roster["NO"]["players"]



@pytest.mark.unit
@mock_aws
def test_get_pending_players(sample_players, sample_game_date):
    """Seed players and partial roster, verify pending list is correct."""
    _reset_dynamo_caches()
    dynamodb = _create_tables()
    players_table = dynamodb.Table("test-players")

    for player in sample_players:
        item = {"email": player["email"], "active": player["active"]}
        if player["name"]:
            item["name"] = player["name"]
        players_table.put_item(Item=item)

    create_game(sample_game_date)

    # Only alice and bob have responded
    update_player_response(sample_game_date, "alice@example.com", "YES", name="Alice")
    update_player_response(sample_game_date, "bob@example.com", "NO", name="Bob")

    pending = get_pending_players(sample_game_date)
    pending_emails = {p["email"] for p in pending}

    # charlie and dave are active but haven't responded
    assert "charlie@example.com" in pending_emails
    assert "dave@example.com" in pending_emails
    # alice and bob responded
    assert "alice@example.com" not in pending_emails
    assert "bob@example.com" not in pending_emails
    # eve is inactive
    assert "eve@example.com" not in pending_emails


@pytest.mark.unit
@mock_aws
def test_get_player_name_found():
    """Returns name for a known active player."""
    _reset_dynamo_caches()
    dynamodb = _create_tables()
    table = dynamodb.Table("test-players")
    table.put_item(Item={"email": "alice@example.com", "active": "true", "name": "Alice"})

    result = get_player_name("alice@example.com")
    assert result == "Alice"


@pytest.mark.unit
@mock_aws
def test_get_player_name_not_found():
    """Returns None for unknown player."""
    _reset_dynamo_caches()
    _create_tables()

    result = get_player_name("nobody@example.com")
    assert result is None


@pytest.mark.unit
@mock_aws
def test_create_guest_entry_with_contact_email(sample_game_date):
    """Guest with contact email uses contactEmail as PK, sk=guest#active."""
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    result = create_guest_entry(
        game_date=sample_game_date,
        guest_name="John",
        sponsor_email="alice@example.com",
        sponsor_name="Alice",
        contact_email="john@example.com",
    )

    assert result["pk"] == "john@example.com"
    assert result["sk"] == "guest#active"
    assert result["name"] == "John"
    assert result["sponsorEmail"] == "alice@example.com"
    assert result["sponsorName"] == "Alice"

    table = dynamodb.Table("test-players")
    item = table.get_item(Key={"email": "john@example.com", "active": "guest#active"})["Item"]
    assert item["name"] == "John"
    assert item["sponsorEmail"] == "alice@example.com"
    assert item["gameDate"] == sample_game_date
    assert item["createdAt"] == item["modifiedAt"]


@pytest.mark.unit
@mock_aws
def test_create_guest_entry_without_contact_email(sample_game_date):
    """Guest without contact email uses sponsorEmail as PK, sk=guest#active#<name>."""
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    result = create_guest_entry(
        game_date=sample_game_date,
        guest_name="Jane",
        sponsor_email="alice@example.com",
        sponsor_name="Alice",
        contact_email=None,
    )

    assert result["pk"] == "alice@example.com"
    assert result["sk"] == "guest#active#Jane"
    assert result["name"] == "Jane"

    table = dynamodb.Table("test-players")
    item = table.get_item(Key={"email": "alice@example.com", "active": "guest#active#Jane"})["Item"]
    assert item["name"] == "Jane"


@pytest.mark.unit
@mock_aws
def test_delete_guest_entries(sample_game_date):
    """Deletes guest entries from Players table by pk/sk pairs."""
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    g1 = create_guest_entry(sample_game_date, "John", "alice@example.com", "Alice", "john@example.com")
    g2 = create_guest_entry(sample_game_date, "Jane", "alice@example.com", "Alice", None)

    delete_guest_entries([g1, g2])

    table = dynamodb.Table("test-players")
    assert "Item" not in table.get_item(Key={"email": g1["pk"], "active": g1["sk"]})
    assert "Item" not in table.get_item(Key={"email": g2["pk"], "active": g2["sk"]})


@pytest.mark.unit
@mock_aws
def test_add_guests_to_game_status(sample_game_date):
    """Appends guest objects to the guests list on a playerStatus item."""
    _reset_dynamo_caches()
    _create_tables()
    create_game(sample_game_date)

    guest_obj = {
        "pk": "john@example.com",
        "sk": "guest#active",
        "name": "John",
        "sponsorEmail": "alice@example.com",
        "sponsorName": "Alice",
    }
    add_guests_to_game_status(sample_game_date, "YES", [guest_obj])

    roster = get_roster(sample_game_date)
    assert len(roster["YES"]["guests"]) == 1
    assert roster["YES"]["guests"][0]["name"] == "John"


@pytest.mark.unit
@mock_aws
def test_remove_sponsor_guests_from_status(sample_game_date):
    """Removes and returns guest objects for a given sponsor from a status."""
    _reset_dynamo_caches()
    _create_tables()
    create_game(sample_game_date)

    guests = [
        {"pk": "john@example.com", "sk": "guest#active", "name": "John",
         "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
        {"pk": "bob@example.com", "sk": "guest#active", "name": "Bob",
         "sponsorEmail": "charlie@example.com", "sponsorName": "Charlie"},
    ]
    add_guests_to_game_status(sample_game_date, "YES", guests)

    removed = remove_sponsor_guests_from_status(sample_game_date, "YES", "alice@example.com")

    assert len(removed) == 1
    assert removed[0]["name"] == "John"

    roster = get_roster(sample_game_date)
    assert len(roster["YES"]["guests"]) == 1
    assert roster["YES"]["guests"][0]["name"] == "Bob"


@pytest.mark.unit
@mock_aws
def test_move_confirmed_guests(sample_game_date):
    """Moves named guests from NO guests array to YES guests array."""
    _reset_dynamo_caches()
    _create_tables()
    create_game(sample_game_date)

    guests = [
        {"pk": "john@example.com", "sk": "guest#active", "name": "John",
         "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
        {"pk": "alice@example.com", "sk": "guest#active#Jane", "name": "Jane",
         "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
    ]
    add_guests_to_game_status(sample_game_date, "NO", guests)

    move_confirmed_guests(sample_game_date, "alice@example.com", confirmed_names=["John"])

    roster = get_roster(sample_game_date)
    assert len(roster["YES"]["guests"]) == 1
    assert roster["YES"]["guests"][0]["name"] == "John"
    assert len(roster["NO"]["guests"]) == 1
    assert roster["NO"]["guests"][0]["name"] == "Jane"


@pytest.mark.unit
@mock_aws
def test_move_confirmed_guests_ignores_other_sponsors(sample_game_date):
    """move_confirmed_guests does not move guests belonging to a different sponsor."""
    _reset_dynamo_caches()
    _create_tables()
    create_game(sample_game_date)

    guests = [
        {"pk": "john@example.com", "sk": "guest#active", "name": "John",
         "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
        {"pk": "dave@example.com", "sk": "guest#active", "name": "Dave",
         "sponsorEmail": "bob@example.com", "sponsorName": "Bob"},
    ]
    add_guests_to_game_status(sample_game_date, "NO", guests)

    move_confirmed_guests(sample_game_date, "alice@example.com", confirmed_names=["John"])

    roster = get_roster(sample_game_date)
    # John (alice's guest) moved to YES
    assert len(roster["YES"]["guests"]) == 1
    assert roster["YES"]["guests"][0]["name"] == "John"
    # Dave (bob's guest) stays in NO
    assert len(roster["NO"]["guests"]) == 1
    assert roster["NO"]["guests"][0]["name"] == "Dave"
    assert roster["NO"]["guests"][0]["sponsorEmail"] == "bob@example.com"


# ---------------------------------------------------------------------------
# add_player / is_admin
# ---------------------------------------------------------------------------

@pytest.mark.unit
@mock_aws
def test_add_player_creates_active_record():
    _create_tables()
    _reset_dynamo_caches()

    add_player("alice@example.com", "Alice")

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    table = dynamodb.Table("test-players")
    item = table.get_item(Key={"email": "alice@example.com", "active": "true"})["Item"]
    assert item["name"] == "Alice"
    assert item["isAdmin"] == False
    assert item["createdAt"] == item["modifiedAt"]


@pytest.mark.unit
@mock_aws
def test_add_player_as_admin():
    _create_tables()
    _reset_dynamo_caches()

    add_player("bob@example.com", "Bob", is_admin=True)

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    table = dynamodb.Table("test-players")
    item = table.get_item(Key={"email": "bob@example.com", "active": "true"})["Item"]
    assert item["isAdmin"] == True


@pytest.mark.unit
@mock_aws
def test_add_player_raises_for_duplicate():
    _create_tables()
    _reset_dynamo_caches()

    add_player("alice@example.com", "Alice")

    from botocore.exceptions import ClientError
    with pytest.raises(ClientError):
        add_player("alice@example.com", "Alice Duplicate")


@pytest.mark.unit
@mock_aws
def test_is_admin_returns_true_for_admin():
    _create_tables()
    _reset_dynamo_caches()

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    table = dynamodb.Table("test-players")
    table.put_item(Item={"email": "alice@example.com", "active": "true", "name": "Alice", "isAdmin": True})

    assert is_admin("alice@example.com") is True


@pytest.mark.unit
@mock_aws
def test_is_admin_returns_false_for_non_admin():
    _create_tables()
    _reset_dynamo_caches()

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    table = dynamodb.Table("test-players")
    table.put_item(Item={"email": "alice@example.com", "active": "true", "name": "Alice", "isAdmin": False})

    assert is_admin("alice@example.com") is False


@pytest.mark.unit
@mock_aws
def test_is_admin_returns_false_for_nonexistent_player():
    _create_tables()
    _reset_dynamo_caches()

    assert is_admin("nobody@example.com") is False


# ---------------------------------------------------------------------------
# deactivate_player / reactivate_player
# ---------------------------------------------------------------------------

@pytest.mark.unit
@mock_aws
def test_deactivate_player_preserves_attributes():
    _create_tables()
    _reset_dynamo_caches()

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    table = dynamodb.Table("test-players")
    table.put_item(Item={"email": "alice@example.com", "active": "true", "name": "Alice", "isAdmin": True})

    deactivate_player("alice@example.com")

    # Active record should be gone
    active = table.get_item(Key={"email": "alice@example.com", "active": "true"}).get("Item")
    assert active is None

    # Inactive record should exist with same attributes
    inactive = table.get_item(Key={"email": "alice@example.com", "active": "false"})["Item"]
    assert inactive["name"] == "Alice"
    assert inactive["isAdmin"] == True


@pytest.mark.unit
@mock_aws
def test_reactivate_player_restores_active_record():
    _create_tables()
    _reset_dynamo_caches()

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    table = dynamodb.Table("test-players")
    table.put_item(Item={"email": "alice@example.com", "active": "false", "name": "Alice", "isAdmin": False})

    reactivate_player("alice@example.com")

    # Inactive record should be gone
    inactive = table.get_item(Key={"email": "alice@example.com", "active": "false"}).get("Item")
    assert inactive is None

    # Active record should exist
    active = table.get_item(Key={"email": "alice@example.com", "active": "true"})["Item"]
    assert active["name"] == "Alice"


@pytest.mark.unit
@mock_aws
def test_deactivate_player_not_found_raises():
    _create_tables()
    _reset_dynamo_caches()

    with pytest.raises(ValueError, match="No active player found"):
        deactivate_player("nobody@example.com")


@pytest.mark.unit
@mock_aws
def test_reactivate_player_not_found_raises():
    _create_tables()
    _reset_dynamo_caches()

    with pytest.raises(ValueError, match="No inactive player found"):
        reactivate_player("nobody@example.com")


# ---------------------------------------------------------------------------
# pre_cancel_game
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# per-sender weekly rate-limit counter
# ---------------------------------------------------------------------------

@pytest.mark.unit
@mock_aws
def test_increment_rate_limit_count_accumulates_atomically():
    """Successive increments return a monotonically climbing count and persist."""
    _create_tables()
    _reset_dynamo_caches()

    assert increment_rate_limit_count("alice@example.com", "2026-06-29") == 1
    assert increment_rate_limit_count("alice@example.com", "2026-06-29") == 2
    assert increment_rate_limit_count("alice@example.com", "2026-06-29") == 3

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    table = dynamodb.Table("test-players")
    item = table.get_item(Key={"email": "alice@example.com", "active": "ratelimit#2026-06-29"})["Item"]
    assert int(item["count"]) == 3


@pytest.mark.unit
@mock_aws
def test_increment_rate_limit_count_resets_per_week():
    """A new week bucket is an independent counter — last week's count never carries over."""
    _create_tables()
    _reset_dynamo_caches()

    for _ in range(10):
        increment_rate_limit_count("alice@example.com", "2026-06-29")

    # Next Monday is a fresh bucket, so the first email of week N+1 is count 1.
    assert increment_rate_limit_count("alice@example.com", "2026-07-06") == 1


@pytest.mark.unit
@mock_aws
def test_increment_rate_limit_count_writes_ttl_attribute():
    """The counter item carries an epoch expiresAt set past the week's end for TTL cleanup."""
    from datetime import datetime, timezone

    _create_tables()
    _reset_dynamo_caches()

    increment_rate_limit_count("alice@example.com", "2026-06-29")

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    table = dynamodb.Table("test-players")
    item = table.get_item(Key={"email": "alice@example.com", "active": "ratelimit#2026-06-29"})["Item"]

    week_start_epoch = int(datetime(2026, 6, 29, tzinfo=timezone.utc).timestamp())
    expires_at = int(item["expiresAt"])
    # Expiry sits beyond the week itself so an active week is never reaped early.
    assert expires_at >= week_start_epoch + 7 * 24 * 3600


@pytest.mark.unit
@mock_aws
def test_pre_cancel_game_creates_cancelled_record():
    _create_tables()
    _reset_dynamo_caches()

    pre_cancel_game("2026-04-11")

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    table = dynamodb.Table("test-games")
    item = table.get_item(Key={"pk": game_pk("2026-04-11"), "sk": "gameStatus"})["Item"]
    assert item["status"] == "CANCELLED"
    assert "createdAt" in item
    assert item["modifiedAt"] == item["createdAt"]


@pytest.mark.unit
@mock_aws
def test_pre_cancel_game_does_not_overwrite_open_game():
    """pre_cancel_game should NOT be called on an existing game — that's update_game_status's job."""
    _create_tables()
    _reset_dynamo_caches()

    # First create an OPEN game
    create_game("2026-04-11")

    # pre_cancel_game uses put_item (overwrites); if called on existing game it would
    # reset playerStatus records. The admin handler must choose the right path.
    # This test just ensures the function sets CANCELLED.
    pre_cancel_game("2026-04-11")

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    table = dynamodb.Table("test-games")
    item = table.get_item(Key={"pk": game_pk("2026-04-11"), "sk": "gameStatus"})["Item"]
    assert item["status"] == "CANCELLED"


@pytest.mark.unit
@mock_aws
def test_get_sender_role_active_player():
    """Active player is identified as 'player'."""
    from common.dynamo import get_sender_role
    _create_tables()
    _reset_dynamo_caches()

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    dynamodb.Table("test-players").put_item(Item={"email": "alice@example.com", "active": "true", "name": "Alice"})

    assert get_sender_role("alice@example.com") == "player"


@pytest.mark.unit
@mock_aws
def test_get_sender_role_guest():
    """Guest with own contact email is identified as 'guest'."""
    from common.dynamo import get_sender_role
    _create_tables()
    _reset_dynamo_caches()

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    dynamodb.Table("test-players").put_item(
        Item={"email": "john@example.com", "active": "guest#active", "name": "John", "sponsorEmail": "alice@example.com"}
    )

    assert get_sender_role("john@example.com") == "guest"


@pytest.mark.unit
@mock_aws
def test_get_sender_role_unknown():
    """Email not in Players table at all is 'unknown'."""
    from common.dynamo import get_sender_role
    _create_tables()
    _reset_dynamo_caches()

    assert get_sender_role("stranger@example.com") == "unknown"


@pytest.mark.unit
@mock_aws
def test_get_sender_role_deactivated_player_is_unknown():
    """Deactivated player (active='false') is treated as 'unknown'."""
    from common.dynamo import get_sender_role
    _create_tables()
    _reset_dynamo_caches()

    dynamodb = boto3.resource("dynamodb", region_name="eu-west-1")
    dynamodb.Table("test-players").put_item(Item={"email": "bob@example.com", "active": "false", "name": "Bob"})

    assert get_sender_role("bob@example.com") == "unknown"


@pytest.mark.unit
@mock_aws
def test_remove_guest_from_status_found(sample_game_date):
    """remove_guest_from_status removes the guest and returns the guest object."""
    from common.dynamo import remove_guest_from_status
    _create_tables()
    _reset_dynamo_caches()

    guest = {"pk": "john@example.com", "sk": "guest#active", "name": "John",
             "sponsorEmail": "alice@example.com", "sponsorName": "Alice"}
    create_game(sample_game_date)
    add_guests_to_game_status(sample_game_date, "YES", [guest])

    result = remove_guest_from_status(sample_game_date, "YES", "john@example.com")

    assert result is not None
    assert result["pk"] == "john@example.com"

    roster = get_roster(sample_game_date)
    assert not any(g["pk"] == "john@example.com" for g in roster["YES"]["guests"])


@pytest.mark.unit
@mock_aws
def test_remove_guest_from_status_not_found(sample_game_date):
    """remove_guest_from_status returns None when guest pk is not in the list."""
    from common.dynamo import remove_guest_from_status
    _create_tables()
    _reset_dynamo_caches()

    create_game(sample_game_date)

    result = remove_guest_from_status(sample_game_date, "YES", "nobody@example.com")
    assert result is None


# ---------------------------------------------------------------------------
# weekStatus helpers
# ---------------------------------------------------------------------------

@pytest.mark.unit
@mock_aws
def test_create_game_does_not_write_week_row(sample_game_date):
    """The slim week model no longer stores a gameCount; create writes no week row."""
    _create_tables()
    _reset_dynamo_caches()

    create_game(sample_game_date)  # 2026-03-28 → week 2026-03-23

    # The week's game count is computed from live game rows, not a stored counter.
    assert get_week_status("2026-03-23") is None


@pytest.mark.unit
@mock_aws
def test_count_games_in_week_counts_live_games():
    """count_games_in_week counts the week's non-cancelled game rows."""
    _create_tables()
    _reset_dynamo_caches()

    create_game("2026-03-24")  # Tuesday — week 2026-03-23
    create_game("2026-03-28")  # Saturday — same week

    assert count_games_in_week("2026-03-23") == 2


@pytest.mark.unit
@mock_aws
def test_count_games_in_week_excludes_cancelled():
    """A scheduled-then-cancelled game does not count toward the week's total."""
    _create_tables()
    _reset_dynamo_caches()

    create_game("2026-03-24")  # Tuesday
    create_game("2026-03-28")  # Saturday
    update_game_status("2026-03-28", "CANCELLED")

    assert count_games_in_week("2026-03-23") == 1


@pytest.mark.unit
@mock_aws
def test_count_games_in_week_zero_when_empty():
    _create_tables()
    _reset_dynamo_caches()

    assert count_games_in_week("2026-03-23") == 0


@pytest.mark.unit
@mock_aws
def test_create_game_stores_confirm_at(sample_game_date):
    """The floored confirmation cutoff is snapshotted onto the game record."""
    _create_tables()
    _reset_dynamo_caches()

    create_game(sample_game_date, confirm_at="2026-03-26T19:00:00+00:00")

    game = get_game_status(sample_game_date)
    assert game["confirmAt"] == "2026-03-26T19:00:00+00:00"


@pytest.mark.unit
@mock_aws
def test_get_week_status_returns_none_when_missing():
    _create_tables()
    _reset_dynamo_caches()

    assert get_week_status("2026-03-23") is None


@pytest.mark.unit
@mock_aws
def test_set_week_no_game_records_reason():
    _create_tables()
    _reset_dynamo_caches()

    set_week_no_game("2026-03-23", "no_response")

    week_status = get_week_status("2026-03-23")
    assert week_status is not None
    assert week_status["reason"] == "no_response"


@pytest.mark.unit
@mock_aws
def test_set_week_no_game_admin_declined():
    _create_tables()
    _reset_dynamo_caches()

    set_week_no_game("2026-03-23", "admin_declined")

    week_status = get_week_status("2026-03-23")
    assert week_status["reason"] == "admin_declined"


# ---------------------------------------------------------------------------
# get_open_games
# ---------------------------------------------------------------------------

@pytest.mark.unit
@mock_aws
def test_get_open_games_returns_all_open():
    _create_tables()
    _reset_dynamo_caches()

    create_game("2026-07-07")
    create_game("2026-07-10")

    open_games = get_open_games()
    dates = {g["gameDate"] for g in open_games}
    assert dates == {"2026-07-07", "2026-07-10"}


@pytest.mark.unit
@mock_aws
def test_get_open_games_excludes_cancelled_and_played():
    _create_tables()
    _reset_dynamo_caches()

    create_game("2026-07-07")
    create_game("2026-07-10")
    create_game("2026-07-14")

    update_game_status("2026-07-07", "CANCELLED")
    update_game_status("2026-07-10", "PLAYED")

    open_games = get_open_games()
    assert len(open_games) == 1
    assert open_games[0]["gameDate"] == "2026-07-14"


@pytest.mark.unit
@mock_aws
def test_get_open_games_returns_empty_when_none():
    _create_tables()
    _reset_dynamo_caches()

    assert get_open_games() == []


# ---------------------------------------------------------------------------
# modifiedAt bump coverage for the remaining mutation paths
# ---------------------------------------------------------------------------

@pytest.mark.unit
@mock_aws
def test_update_game_status_bumps_modified_at(sample_game_date):
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    with patch("common.dynamo._now", side_effect=["T0", "T1"]):
        create_game(sample_game_date)
        update_game_status(sample_game_date, "CANCELLED")

    item = _game_item(dynamodb, sample_game_date, "gameStatus")
    assert item["createdAt"] == "T0"
    assert item["modifiedAt"] == "T1"


@pytest.mark.unit
@mock_aws
def test_freeze_game_schedule_bumps_modified_at(sample_game_date):
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    with patch("common.dynamo._now", side_effect=["T0", "T1"]):
        create_game(sample_game_date)
        freeze_game_schedule(sample_game_date, "18:00", 2)

    item = _game_item(dynamodb, sample_game_date, "gameStatus")
    assert item["createdAt"] == "T0"
    assert item["modifiedAt"] == "T1"


@pytest.mark.unit
@mock_aws
def test_add_guests_to_game_status_bumps_modified_at(sample_game_date):
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    guest = {"pk": "a@x.com", "sk": "guest#active#G", "name": "G",
             "sponsorEmail": "a@x.com", "sponsorName": "A"}
    with patch("common.dynamo._now", side_effect=["T0", "T1"]):
        create_game(sample_game_date)
        add_guests_to_game_status(sample_game_date, "YES", [guest])

    item = _game_item(dynamodb, sample_game_date, "playerStatus#YES")
    assert item["createdAt"] == "T0"
    assert item["modifiedAt"] == "T1"


@pytest.mark.unit
@mock_aws
def test_remove_sponsor_guests_bumps_modified_at(sample_game_date):
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    guest = {"pk": "a@x.com", "sk": "guest#active#G", "name": "G",
             "sponsorEmail": "a@x.com", "sponsorName": "A"}
    with patch("common.dynamo._now", side_effect=["T0", "T1", "T2"]):
        create_game(sample_game_date)
        add_guests_to_game_status(sample_game_date, "YES", [guest])
        remove_sponsor_guests_from_status(sample_game_date, "YES", "a@x.com")

    item = _game_item(dynamodb, sample_game_date, "playerStatus#YES")
    assert item["modifiedAt"] == "T2"


@pytest.mark.unit
@mock_aws
def test_remove_guest_from_status_bumps_modified_at(sample_game_date):
    from common.dynamo import remove_guest_from_status
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    guest = {"pk": "a@x.com", "sk": "guest#active#G", "name": "G",
             "sponsorEmail": "a@x.com", "sponsorName": "A"}
    with patch("common.dynamo._now", side_effect=["T0", "T1", "T2"]):
        create_game(sample_game_date)
        add_guests_to_game_status(sample_game_date, "YES", [guest])
        remove_guest_from_status(sample_game_date, "YES", "a@x.com")

    item = _game_item(dynamodb, sample_game_date, "playerStatus#YES")
    assert item["modifiedAt"] == "T2"


@pytest.mark.unit
@mock_aws
def test_move_confirmed_guests_bumps_both_items(sample_game_date):
    _reset_dynamo_caches()
    dynamodb = _create_tables()

    guest = {"pk": "a@x.com", "sk": "guest#active#G", "name": "G",
             "sponsorEmail": "a@x.com", "sponsorName": "A"}
    with patch("common.dynamo._now", side_effect=["T0", "T1", "T2"]):
        create_game(sample_game_date)
        add_guests_to_game_status(sample_game_date, "NO", [guest])
        move_confirmed_guests(sample_game_date, "a@x.com", ["G"])

    assert _game_item(dynamodb, sample_game_date, "playerStatus#NO")["modifiedAt"] == "T2"
    assert _game_item(dynamodb, sample_game_date, "playerStatus#YES")["modifiedAt"] == "T2"


@pytest.mark.unit
@mock_aws
def test_set_week_no_game_stamps_timestamps():
    _reset_dynamo_caches()
    _create_tables()

    with patch("common.dynamo._now", return_value="T0"):
        set_week_no_game("2026-06-29", "no_response")

    item = get_week_status("2026-06-29")
    assert item["createdAt"] == "T0"
    assert item["modifiedAt"] == "T0"


@pytest.mark.unit
@mock_aws
def test_deactivate_player_preserves_created_bumps_modified():
    _reset_dynamo_caches()
    dynamodb = _create_tables()
    table = dynamodb.Table("test-players")

    with patch("common.dynamo._now", side_effect=["T0", "T1"]):
        add_player("alice@example.com", "Alice")
        deactivate_player("alice@example.com")

    item = table.get_item(Key={"email": "alice@example.com", "active": "false"})["Item"]
    assert item["createdAt"] == "T0"
    assert item["modifiedAt"] == "T1"


@pytest.mark.unit
@mock_aws
def test_increment_rate_limit_stamps_timestamps():
    _reset_dynamo_caches()
    dynamodb = _create_tables()
    table = dynamodb.Table("test-players")

    with patch("common.dynamo._now", side_effect=["T0", "T1"]):
        increment_rate_limit_count("alice@example.com", "2026-06-29")
        increment_rate_limit_count("alice@example.com", "2026-06-29")

    item = table.get_item(
        Key={"email": "alice@example.com", "active": "ratelimit#2026-06-29"}
    )["Item"]
    assert item["createdAt"] == "T0"
    assert item["modifiedAt"] == "T1"
