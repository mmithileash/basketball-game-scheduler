from datetime import datetime, timezone

import pytest

from admin_processor.handler import handler

# A fixed "now" well before the July 2026 game dates used across the scheduling
# tests, so those games clear the 48-hour viability guard deterministically.
_FIXED_NOW = datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc)


def _patch_now(mocker, now=_FIXED_NOW):
    return mocker.patch("admin_processor.handler._now", return_value=now)


def _make_s3_event(bucket: str, key: str) -> dict:
    return {
        "Records": [{
            "s3": {
                "bucket": {"name": bucket},
                "object": {"key": key},
            }
        }]
    }


def _patch_s3(mocker, sender: str, subject: str, body: str):
    return mocker.patch(
        "admin_processor.handler.fetch_email_from_s3",
        return_value=(sender, subject, body),
    )


@pytest.mark.unit
def test_non_admin_sender_is_rejected(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=False)
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "notadmin@example.com", "Cancel", "Cancel game")

    result = handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    assert result["statusCode"] == 403
    mock_send.assert_called_once()
    call_args = mock_send.call_args[0]
    assert "permission" in call_args[2].lower() or "not authorised" in call_args[2].lower()


@pytest.mark.unit
def test_cancel_game_advance_creates_cancelled_record(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "CANCEL_GAME",
        "game_date": "2026-04-11",
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [],
    })
    mocker.patch("admin_processor.handler.get_game_status", return_value=None)
    mock_pre_cancel = mocker.patch("admin_processor.handler.pre_cancel_game")
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Cancel", "Cancel game on April 11")

    result = handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    assert result["statusCode"] == 200
    mock_pre_cancel.assert_called_once_with("2026-04-11")
    mock_send.assert_called_once()  # only the admin confirmation


@pytest.mark.unit
def test_cancel_game_open_updates_status_and_broadcasts(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "CANCEL_GAME",
        "game_date": "2026-04-11",
        "email": None,
        "name": None,
        "is_admin": None,
    })
    mocker.patch("admin_processor.handler.get_game_status", return_value={"gameDate": "2026-04-11", "status": "OPEN"})
    mock_update = mocker.patch("admin_processor.handler.update_game_status")
    mocker.patch("admin_processor.handler.get_roster", return_value={
        "YES": {"players": {"alice@example.com": {"name": "Alice"}, "bob@example.com": {"name": "Bob"}}, "guests": []},
        "NO": {"players": {}, "guests": []},
        "MAYBE": {"players": {"charlie@example.com": {"name": "Charlie"}}, "guests": []},
    })
    mock_send = mocker.patch("admin_processor.handler.send_admin_cancelled_broadcast")
    mock_send_email = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Cancel", "Cancel game on April 11")

    result = handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    assert result["statusCode"] == 200
    mock_update.assert_called_once_with("2026-04-11", "CANCELLED")
    assert mock_send.call_count == 3
    mock_send.assert_any_call("alice@example.com", "2026-04-11", include_unsubscribe=True, reason=None)
    mock_send.assert_any_call("bob@example.com", "2026-04-11", include_unsubscribe=True, reason=None)
    mock_send.assert_any_call("charlie@example.com", "2026-04-11", include_unsubscribe=True, reason=None)
    mock_send_email.assert_called_once()


def _setup_open_cancel_with_guest(mocker, reason):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "CANCEL_GAME",
        "game_date": "2026-04-19",
        "reason": reason,
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [],
    })
    mocker.patch("admin_processor.handler.get_game_status", return_value={"status": "OPEN"})
    mocker.patch("admin_processor.handler.update_game_status")
    mocker.patch("admin_processor.handler._stop_game_sfn_execution")
    mocker.patch("admin_processor.handler.get_roster", return_value={
        "YES": {
            "players": {"alice@example.com": {"name": "Alice"}},
            "guests": [
                {"pk": "john@example.com", "sk": "guest#active", "name": "John",
                 "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
            ],
        },
        "MAYBE": {"players": {}, "guests": []},
    })
    mock_broadcast = mocker.patch("admin_processor.handler.send_admin_cancelled_broadcast")
    mock_send_email = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Cancel", "Cancel 2026-04-19, the gym is closed")
    return mock_broadcast, mock_send_email


@pytest.mark.unit
def test_cancel_game_passes_reason_to_players_and_guests(mocker):
    mock_broadcast, mock_send_email = _setup_open_cancel_with_guest(mocker, "the gym is closed")

    handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    mock_broadcast.assert_any_call(
        "alice@example.com", "2026-04-19", include_unsubscribe=True, reason="the gym is closed"
    )
    mock_broadcast.assert_any_call("john@example.com", "2026-04-19", reason="the gym is closed")
    admin_reply = mock_send_email.call_args[0][2]
    assert "the gym is closed" in admin_reply


@pytest.mark.unit
def test_cancel_game_blank_reason_is_treated_as_none(mocker):
    mock_broadcast, mock_send_email = _setup_open_cancel_with_guest(mocker, "   ")

    handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    for call in mock_broadcast.call_args_list:
        assert call.kwargs["reason"] is None
    assert "Reason" not in mock_send_email.call_args[0][2]


@pytest.mark.unit
def test_cancel_game_missing_date_sends_error(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "CANCEL_GAME",
        "game_date": None,
        "email": None,
        "name": None,
        "is_admin": None,
    })
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Cancel", "Cancel the game")

    result = handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    assert result["statusCode"] == 200
    mock_send.assert_called_once()
    assert "date" in mock_send.call_args[0][2].lower()


@pytest.mark.unit
def test_add_player_creates_record(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "ADD_PLAYER",
        "game_date": None,
        "email": "newplayer@example.com",
        "name": "New Player",
        "is_admin": False,
    })
    mock_add = mocker.patch("admin_processor.handler.add_player")
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Add", "Add player newplayer@example.com New Player")

    result = handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    assert result["statusCode"] == 200
    mock_add.assert_called_once_with("newplayer@example.com", "New Player", is_admin=False)
    mock_send.assert_called_once()


@pytest.mark.unit
def test_add_admin_creates_admin_record(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "ADD_ADMIN",
        "game_date": None,
        "email": "newadmin@example.com",
        "name": "New Admin",
        "is_admin": True,
    })
    mock_add = mocker.patch("admin_processor.handler.add_player")
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Add Admin", "Add admin newadmin@example.com New Admin")

    result = handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    assert result["statusCode"] == 200
    mock_add.assert_called_once_with("newadmin@example.com", "New Admin", is_admin=True)


@pytest.mark.unit
def test_deactivate_player(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "DEACTIVATE_PLAYER",
        "game_date": None,
        "email": "alice@example.com",
        "name": None,
        "is_admin": None,
    })
    mock_deactivate = mocker.patch("admin_processor.handler.deactivate_player")
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Remove", "Deactivate alice@example.com")

    result = handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    assert result["statusCode"] == 200
    mock_deactivate.assert_called_once_with("alice@example.com")


@pytest.mark.unit
def test_reactivate_player(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "REACTIVATE_PLAYER",
        "game_date": None,
        "email": "alice@example.com",
        "name": None,
        "is_admin": None,
    })
    mock_reactivate = mocker.patch("admin_processor.handler.reactivate_player")
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Reactivate", "Reactivate alice@example.com")

    result = handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    assert result["statusCode"] == 200
    mock_reactivate.assert_called_once_with("alice@example.com")


@pytest.mark.unit
def test_unknown_intent_sends_error_reply(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "UNKNOWN",
        "game_date": None,
        "email": None,
        "name": None,
        "is_admin": None,
    })
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "??", "blahrgh")

    result = handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    assert result["statusCode"] == 200
    mock_send.assert_called_once()
    assert "understand" in mock_send.call_args[0][2].lower()


@pytest.mark.unit
def test_cancel_game_notifies_guests_with_contact_email(mocker):
    """Cancelling an OPEN game also emails guests with their own contact email."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.get_game_status",
                 return_value={"status": "OPEN"})
    mocker.patch("admin_processor.handler.update_game_status")
    mocker.patch("admin_processor.handler.get_roster", return_value={
        "YES": {
            "players": {"alice@example.com": {"name": "Alice"}},
            "guests": [
                {"pk": "john@example.com", "sk": "guest#active", "name": "John",
                 "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
                {"pk": "alice@example.com", "sk": "guest#active#Jane", "name": "Jane",
                 "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
            ],
        },
        "MAYBE": {"players": {}, "guests": []},
    })
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "CANCEL_GAME",
        "game_date": "2026-04-19",
        "email": None,
        "name": None,
        "is_admin": None,
    })
    mock_broadcast = mocker.patch("admin_processor.handler.send_admin_cancelled_broadcast")
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Cancel", "Cancel game 2026-04-19")

    result = handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    assert result["statusCode"] == 200
    broadcast_recipients = {call[0][0] for call in mock_broadcast.call_args_list}
    # alice (player) and john (guest with contact email) should be notified
    assert "alice@example.com" in broadcast_recipients
    assert "john@example.com" in broadcast_recipients
    # Jane has no own email (sk=guest#active#Jane), should NOT get a direct email
    assert broadcast_recipients == {"alice@example.com", "john@example.com"}


@pytest.mark.unit
def test_cancel_game_broadcast_includes_unsubscribe_for_players_not_guests(mocker):
    """Players notified of admin cancellation receive the unsubscribe footer; guests do not."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "CANCEL_GAME",
        "game_date": "2026-04-19",
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [],
    })
    mocker.patch("admin_processor.handler.get_game_status",
                 return_value={"status": "OPEN"})
    mocker.patch("admin_processor.handler.update_game_status")
    mocker.patch("admin_processor.handler.get_roster", return_value={
        "YES": {
            "players": {"alice@example.com": {"name": "Alice"}},
            "guests": [
                {"pk": "john@example.com", "sk": "guest#active", "name": "John",
                 "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
            ],
        },
        "MAYBE": {"players": {}, "guests": []},
    })
    mock_broadcast = mocker.patch("admin_processor.handler.send_admin_cancelled_broadcast")
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Cancel", "Cancel 2026-04-19")

    handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    # Player call must include include_unsubscribe=True
    player_calls = [c for c in mock_broadcast.call_args_list if c[0][0] == "alice@example.com"]
    assert len(player_calls) == 1
    assert player_calls[0].kwargs.get("include_unsubscribe") is True

    # Guest call must NOT set include_unsubscribe=True
    guest_calls = [c for c in mock_broadcast.call_args_list if c[0][0] == "john@example.com"]
    assert len(guest_calls) == 1
    assert not guest_calls[0].kwargs.get("include_unsubscribe", False)


# ---------------------------------------------------------------------------
# SCHEDULE_GAMES
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_schedule_games_unspecified_creates_default_two_tier_policy(mocker):
    """A game with neither time nor duration seeds a default (non-fixed) policy."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None,
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [
            {"date": "2026-07-07", "startTime": None, "durationHours": None},
            {"date": "2026-07-10", "startTime": None, "durationHours": None},
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mock_sfn = mocker.MagicMock()
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mock_sfn)
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Tuesday and Thursday")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    assert mock_create.call_count == 2
    dates = {call[0][0] for call in mock_create.call_args_list}
    assert dates == {"2026-07-07", "2026-07-10"}
    # Each game seeded with a two-tier (non-fixed) policy
    from common.policy import is_fixed
    for call in mock_create.call_args_list:
        policy = call[0][1]
        assert is_fixed(policy) is False
        assert policy["longGame"] != policy["shortGame"]
    assert mock_sfn.start_execution.call_count == 2
    mock_send.assert_called_once()


@pytest.mark.unit
def test_schedule_games_fully_specified_creates_fixed_policy(mocker):
    """A game with both time and duration seeds a fixed policy (equal tiers)."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None,
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [
            {"date": "2026-07-11", "startTime": "9:00 AM", "durationHours": 2},
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mock_sfn = mocker.MagicMock()
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mock_sfn)
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Saturday, 2 hours from 9am")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_called_once()
    game_date, policy = mock_create.call_args[0]
    assert game_date == "2026-07-11"
    from common.policy import is_fixed
    assert is_fixed(policy) is True
    assert policy["longGame"] == {"startTime": "9:00 AM", "durationHours": 2}
    assert policy["shortGame"] == {"startTime": "9:00 AM", "durationHours": 2}
    assert mock_sfn.start_execution.call_count == 1


@pytest.mark.unit
def test_schedule_games_partial_holds_whole_batch(mocker):
    """A partial game (only one of time/duration) holds the entire batch."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None,
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [
            {"date": "2026-07-07", "startTime": None, "durationHours": None},
            {"date": "2026-07-11", "startTime": "9:00 AM", "durationHours": None},
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mock_sfn = mocker.MagicMock()
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mock_sfn)
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Tuesday, and Saturday from 9am")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    # No games created, no lifecycle executions started
    mock_create.assert_not_called()
    mock_sfn.start_execution.assert_not_called()
    # A single clarification email is sent, naming the partial game and missing field
    mock_send.assert_called_once()
    body = mock_send.call_args[0][2]
    assert "2026-07-11" in body
    assert "duration" in body.lower()


@pytest.mark.unit
def test_schedule_games_without_location_defaults(mocker):
    """A game with no venue details is created with location=None (config default)."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [
            {"date": "2026-07-07", "startTime": None, "durationHours": None,
             "location": None, "mapUrl": None},
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mocker.MagicMock())
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Tuesday")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_called_once()
    assert mock_create.call_args.kwargs["location"] is None


@pytest.mark.unit
def test_schedule_games_with_location_override_snapshots_it(mocker):
    """A venue name plus a valid map URL is snapshotted as the game's location."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [
            {"date": "2026-07-07", "startTime": None, "durationHours": None,
             "location": "The YMCA", "mapUrl": "https://maps.app/xyz"},
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mocker.MagicMock())
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Tuesday at the YMCA, map https://maps.app/xyz")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_called_once()
    assert mock_create.call_args.kwargs["location"] == {
        "name": "The YMCA", "mapUrl": "https://maps.app/xyz",
    }


@pytest.mark.unit
def test_schedule_games_without_cost_defaults(mocker):
    """A game with no cost mentioned is created with hourly_rate=None (config default)."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [
            {"date": "2026-07-07", "startTime": None, "durationHours": None,
             "location": None, "mapUrl": None, "costPerHour": None},
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mocker.MagicMock())
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Tuesday")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_called_once()
    assert mock_create.call_args.kwargs["hourly_rate"] is None


@pytest.mark.unit
def test_schedule_games_with_cost_override_snapshots_it(mocker):
    """A per-hour cost mentioned by the admin is passed through to create_game."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [
            {"date": "2026-07-07", "startTime": None, "durationHours": None,
             "location": None, "mapUrl": None, "costPerHour": 50},
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mocker.MagicMock())
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Tuesday, €50 per hour")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_called_once()
    assert mock_create.call_args.kwargs["hourly_rate"] == 50


@pytest.mark.unit
def test_schedule_games_zero_cost_is_free_game(mocker):
    """A €0 per-hour cost is a valid free game, passed through verbatim."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [
            {"date": "2026-07-07", "startTime": None, "durationHours": None,
             "location": None, "mapUrl": None, "costPerHour": 0},
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mocker.MagicMock())
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Tuesday, free court")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_called_once()
    assert mock_create.call_args.kwargs["hourly_rate"] == 0


@pytest.mark.unit
@pytest.mark.parametrize("raw_cost, expected", [("50", 50.0), ("€42.50", 42.5)])
def test_schedule_games_numeric_string_cost_is_coerced(mocker, raw_cost, expected):
    """A stringified/€-prefixed rate from the model is coerced, not rejected."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [
            {"date": "2026-07-07", "startTime": None, "durationHours": None,
             "location": None, "mapUrl": None, "costPerHour": raw_cost},
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mocker.MagicMock())
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Tuesday")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_called_once()
    assert mock_create.call_args.kwargs["hourly_rate"] == expected


@pytest.mark.unit
@pytest.mark.parametrize("bad_cost", [-5, "expensive"])
def test_schedule_games_invalid_cost_holds_whole_batch(mocker, bad_cost):
    """A negative or non-numeric cost holds the entire batch with a clear ask."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [
            {"date": "2026-07-11", "startTime": None, "durationHours": None,
             "location": None, "mapUrl": None, "costPerHour": bad_cost},
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mock_sfn = mocker.MagicMock()
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mock_sfn)
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Saturday, weird cost")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_not_called()
    mock_sfn.start_execution.assert_not_called()
    mock_send.assert_called_once()
    body = mock_send.call_args[0][2]
    assert "2026-07-11" in body
    assert "cost" in body.lower()


@pytest.mark.unit
@pytest.mark.parametrize("location, map_url, missing_hint", [
    ("The YMCA", None, "map link"),
    (None, "https://maps.app/xyz", "name"),
    ("The YMCA", "not-a-url", "map link"),
])
def test_schedule_games_partial_location_holds_whole_batch(mocker, location, map_url, missing_hint):
    """An incomplete venue (name without valid URL, or URL without name) holds the batch."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [
            {"date": "2026-07-11", "startTime": None, "durationHours": None,
             "location": location, "mapUrl": map_url},
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mock_sfn = mocker.MagicMock()
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mock_sfn)
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Saturday somewhere")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_not_called()
    mock_sfn.start_execution.assert_not_called()
    mock_send.assert_called_once()
    body = mock_send.call_args[0][2]
    assert "2026-07-11" in body
    assert missing_hint in body.lower()


@pytest.mark.unit
def test_schedule_games_sfn_already_exists_is_noop(mocker):
    """ExecutionAlreadyExists during start_execution is silently ignored."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None,
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [{"date": "2026-07-07", "startTime": None, "durationHours": None}],
    })
    mocker.patch("admin_processor.handler.create_game")
    mock_sfn = mocker.MagicMock()
    mock_sfn.start_execution.side_effect = mock_sfn.exceptions.ExecutionAlreadyExists(
        {"Error": {"Code": "ExecutionAlreadyExists", "Message": "already exists"}}, "StartExecution"
    )
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mock_sfn)
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Tuesday")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200


@pytest.mark.unit
def test_schedule_games_empty_parse_sends_error(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None,
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [],
    })
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "umm maybe")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    assert "parse" in mock_send.call_args[0][2].lower() or "date" in mock_send.call_args[0][2].lower()


# ---------------------------------------------------------------------------
# NO_GAMES_THIS_WEEK
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_no_games_this_week_notifies_all_players(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "NO_GAMES_THIS_WEEK",
        "game_date": None,
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [],
    })
    mock_set_no_game = mocker.patch("admin_processor.handler.set_week_no_game")
    mocker.patch(
        "admin_processor.handler.get_active_players",
        return_value=[
            {"email": "alice@example.com", "name": "Alice"},
            {"email": "bob@example.com", "name": "Bob"},
        ],
    )
    mock_notify = mocker.patch("admin_processor.handler.send_no_game_this_week")
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re:", "No games this week")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_set_no_game.assert_called_once()
    _, reason = mock_set_no_game.call_args[0]
    assert reason == "admin_declined"
    assert mock_notify.call_count == 2


# ---------------------------------------------------------------------------
# CANCEL_GAME + SFN stop (Slice 5)
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_cancel_game_stops_sfn_execution(mocker):
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "CANCEL_GAME",
        "game_date": "2026-07-07",
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [],
    })
    mocker.patch("admin_processor.handler.get_game_status", return_value={"status": "OPEN"})
    mocker.patch("admin_processor.handler.update_game_status")
    mocker.patch("admin_processor.handler.get_roster", return_value={
        "YES": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    })
    mock_sfn = mocker.MagicMock()
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mock_sfn)
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Cancel", "Cancel 2026-07-07")

    handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    mock_sfn.stop_execution.assert_called_once()
    call_kwargs = mock_sfn.stop_execution.call_args[1]
    assert "game-2026-07-07" in call_kwargs["executionArn"]


@pytest.mark.unit
def test_cancel_game_sfn_not_found_is_ignored(mocker):
    """ExecutionDoesNotExist from stop_execution is silently ignored."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "CANCEL_GAME",
        "game_date": "2026-07-07",
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [],
    })
    mocker.patch("admin_processor.handler.get_game_status", return_value={"status": "OPEN"})
    mocker.patch("admin_processor.handler.update_game_status")
    mocker.patch("admin_processor.handler.get_roster", return_value={
        "YES": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    })
    mock_sfn = mocker.MagicMock()
    mock_sfn.stop_execution.side_effect = Exception("ExecutionDoesNotExist: does not exist")
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mock_sfn)
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Cancel", "Cancel 2026-07-07")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200


# ---------------------------------------------------------------------------
# 48h viability guard + shared now (Unit 5)
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_schedule_game_too_soon_holds_whole_batch(mocker):
    """A game starting under 48h from now holds the whole batch — nothing scheduled."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker, datetime(2026, 7, 25, 10, 0, tzinfo=timezone.utc))
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [
            {"date": "2026-08-15", "startTime": None, "durationHours": None},
            {"date": "2026-07-26", "startTime": None, "durationHours": None},  # 24h away
        ],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mock_sfn = mocker.MagicMock()
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mock_sfn)
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Saturday and tomorrow")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_not_called()
    mock_sfn.start_execution.assert_not_called()
    mock_send.assert_called_once()
    body = mock_send.call_args[0][2]
    assert "2026-07-26" in body
    assert "48" in body


@pytest.mark.unit
def test_schedule_game_exactly_48h_is_allowed(mocker):
    """A game starting exactly 48h away passes the guard and is scheduled."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker, datetime(2026, 7, 25, 10, 0, tzinfo=timezone.utc))
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        # default policy earliest tier is 10:00; 2026-07-27 10:00 is exactly 48h out
        "games": [{"date": "2026-07-27", "startTime": None, "durationHours": None}],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mocker.MagicMock())
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Monday")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_called_once()


@pytest.mark.unit
def test_schedule_unparseable_start_time_holds_batch(mocker):
    """An admin-supplied start time the parser can't read holds the whole batch."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker, datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc))
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [{"date": "2026-08-01", "startTime": "quarter to tea", "durationHours": 2}],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mock_sfn = mocker.MagicMock()
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mock_sfn)
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Saturday at quarter to tea")

    result = handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    assert result["statusCode"] == 200
    mock_create.assert_not_called()
    mock_sfn.start_execution.assert_not_called()
    mock_send.assert_called_once()
    body = mock_send.call_args[0][2]
    assert "2026-08-01" in body
    assert "start time" in body.lower()


@pytest.mark.unit
def test_default_policy_unparseable_config_time_fails_loud(mocker):
    """A config-default start time that can't be parsed is a deploy misconfig — fail loud,
    not a batch-hold blaming the admin for a time they never supplied."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker, datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc))
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [{"date": "2026-08-01", "startTime": None, "durationHours": None}],
    })
    # A default policy whose tier start times are garbage (misconfigured env).
    mocker.patch("admin_processor.handler.default_policy", return_value={
        "minPlayers": 6, "threshold": 10,
        "longGame": {"startTime": "not-a-time", "durationHours": 2},
        "shortGame": {"startTime": "not-a-time", "durationHours": 1},
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Saturday")

    with pytest.raises(ValueError):
        handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    mock_create.assert_not_called()
    # No misleading "couldn't understand the start time 'None'" batch-hold email.
    mock_send.assert_not_called()


@pytest.mark.unit
def test_schedule_stores_floored_confirm_at(mocker):
    """create_game receives the floored confirm_at snapshotted onto the record."""
    from common.date_utils import sfn_timestamps_for_game
    from common.policy import default_policy
    from common.config import load_config

    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    now = datetime(2026, 7, 25, 10, 0, tzinfo=timezone.utc)
    _patch_now(mocker, now)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        "games": [{"date": "2026-08-01", "startTime": None, "durationHours": None}],
    })
    mock_create = mocker.patch("admin_processor.handler.create_game")
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mocker.MagicMock())
    mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Saturday")

    handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    expected = sfn_timestamps_for_game("2026-08-01", default_policy(load_config()), now)
    confirm_at = mock_create.call_args.kwargs["confirm_at"]
    assert confirm_at == expected["confirm_at"]
    # floored to the top of the hour
    assert confirm_at.endswith(":00:00+00:00")


@pytest.mark.unit
def test_confirmation_states_announce_date_and_drops_seven_days(mocker):
    """The admin confirmation names the exact announce date and no longer claims '7 days'."""
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    _patch_now(mocker, datetime(2026, 7, 25, 10, 0, tzinfo=timezone.utc))
    mocker.patch("admin_processor.handler.parse_admin_email", return_value={
        "intent": "SCHEDULE_GAMES",
        "game_date": None, "email": None, "name": None, "is_admin": None,
        # far-out game → announce caps at 7 days before = 2026-08-08
        "games": [{"date": "2026-08-15", "startTime": None, "durationHours": None}],
    })
    mocker.patch("admin_processor.handler.create_game")
    mocker.patch("admin_processor.handler._get_sfn_client", return_value=mocker.MagicMock())
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Re: Schedule", "Saturday week after next")

    handler(_make_s3_event("test-email-bucket", "admin/x"), None)

    body = mock_send.call_args[0][2]
    assert "2026-08-08" in body       # exact announce date
    assert "7 day" not in body.lower()  # false "7 days before" claim dropped


def _confirm_slot_parse(game_date="2026-07-11", start_time="6:00 PM", duration_hours=2):
    return {
        "intent": "CONFIRM_GAME_SLOT",
        "game_date": game_date,
        "start_time": start_time,
        "duration_hours": duration_hours,
        "email": None,
        "name": None,
        "is_admin": None,
        "games": [],
    }


def _open_game(confirm_at="2026-07-09T10:00:00+00:00"):
    return {
        "gameDate": "2026-07-11",
        "status": "OPEN",
        "confirmAt": confirm_at,
        "policy": {
            "minPlayers": 6,
            "threshold": 8,
            "longGame": {"startTime": "10:00 AM", "durationHours": 2},
            "shortGame": {"startTime": "11:00 AM", "durationHours": 1},
        },
    }


@pytest.mark.unit
def test_confirm_game_slot_locks_fixed_policy_and_acknowledges(mocker):
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value=_confirm_slot_parse())
    mocker.patch("admin_processor.handler.get_game_status", return_value=_open_game())
    mock_set = mocker.patch("admin_processor.handler.set_admin_confirmed_slot")
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Confirm", "Confirm Saturday for 2 hours at 6pm")

    result = handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    assert result["statusCode"] == 200
    mock_set.assert_called_once()
    game_date, policy = mock_set.call_args[0]
    assert game_date == "2026-07-11"
    tier = {"startTime": "6:00 PM", "durationHours": 2}
    assert policy["longGame"] == tier
    assert policy["shortGame"] == tier
    assert policy["minPlayers"] == 6
    mock_send.assert_called_once()
    ack = mock_send.call_args[0][2]
    assert "6:00 PM" in ack and "2 hours" in ack


def _run_confirm_slot(mocker, parsed, game):
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value=parsed)
    mocker.patch("admin_processor.handler.get_game_status", return_value=game)
    mock_set = mocker.patch("admin_processor.handler.set_admin_confirmed_slot")
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Confirm", "Confirm the game")
    handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)
    mock_send.assert_called_once()
    return mock_set, mock_send.call_args[0][2]


@pytest.mark.unit
def test_confirm_game_slot_rejected_after_confirm_at(mocker):
    # _FIXED_NOW is 2026-07-01 09:00 UTC; the cutoff has just passed.
    mock_set, reply = _run_confirm_slot(
        mocker, _confirm_slot_parse(), _open_game(confirm_at="2026-07-01T09:00:00+00:00")
    )
    mock_set.assert_not_called()
    assert "already been confirmed" in reply


@pytest.mark.unit
def test_confirm_game_slot_rejected_when_game_not_open(mocker):
    game = {**_open_game(), "status": "CANCELLED"}
    mock_set, reply = _run_confirm_slot(mocker, _confirm_slot_parse(), game)
    mock_set.assert_not_called()
    assert "CANCELLED" in reply


@pytest.mark.unit
def test_confirm_game_slot_rejected_when_no_game(mocker):
    mock_set, reply = _run_confirm_slot(mocker, _confirm_slot_parse(), None)
    mock_set.assert_not_called()
    assert "no game" in reply.lower()


@pytest.mark.unit
@pytest.mark.parametrize("overrides", [
    {"start_time": None},
    {"duration_hours": None},
    {"game_date": None},
])
def test_confirm_game_slot_rejected_when_slot_incomplete(mocker, overrides):
    mock_set, reply = _run_confirm_slot(mocker, {**_confirm_slot_parse(), **overrides}, _open_game())
    mock_set.assert_not_called()
    assert "start time" in reply and "hours" in reply


@pytest.mark.unit
@pytest.mark.parametrize("bad_duration", [1.5, 0, -2, "two"])
def test_confirm_game_slot_rejects_non_whole_hour_duration(mocker, bad_duration):
    mock_set, reply = _run_confirm_slot(
        mocker, _confirm_slot_parse(duration_hours=bad_duration), _open_game()
    )
    mock_set.assert_not_called()
    assert "whole number of hours" in reply


@pytest.mark.unit
def test_confirm_game_slot_rejects_unparseable_start_time(mocker):
    mock_set, reply = _run_confirm_slot(
        mocker, _confirm_slot_parse(start_time="teatime"), _open_game()
    )
    mock_set.assert_not_called()
    assert "teatime" in reply


@pytest.mark.unit
def test_confirm_game_slot_can_be_repeated_on_already_fixed_game(mocker):
    game = _open_game()
    tier = {"startTime": "6:00 PM", "durationHours": 2}
    game["policy"] = {**game["policy"], "longGame": tier, "shortGame": dict(tier)}
    game["adminConfirmed"] = True

    mock_set, _ = _run_confirm_slot(
        mocker, _confirm_slot_parse(start_time="9:00 AM", duration_hours=1), game
    )

    _, policy = mock_set.call_args[0]
    assert policy["longGame"] == {"startTime": "9:00 AM", "durationHours": 1}
    assert policy["shortGame"] == {"startTime": "9:00 AM", "durationHours": 1}


@pytest.mark.unit
def test_confirm_game_slot_rejected_when_already_frozen_without_confirm_at(mocker):
    """A legacy game with no confirmAt is still protected once the confirm step froze it."""
    game = {**_open_game(confirm_at=None), "confirmedStartTime": "10:00 AM"}
    mock_set, reply = _run_confirm_slot(mocker, _confirm_slot_parse(), game)
    mock_set.assert_not_called()
    assert "already been confirmed" in reply


@pytest.mark.unit
def test_confirm_game_slot_reports_race_lost_to_confirm_step(mocker):
    """If the conditional write loses to the confirm step, the admin is told nothing changed."""
    _patch_now(mocker)
    mocker.patch("admin_processor.handler.is_admin", return_value=True)
    mocker.patch("admin_processor.handler.parse_admin_email", return_value=_confirm_slot_parse())
    mocker.patch("admin_processor.handler.get_game_status", return_value=_open_game())
    mocker.patch("admin_processor.handler.set_admin_confirmed_slot", return_value=False)
    mock_send = mocker.patch("admin_processor.handler.send_email")
    _patch_s3(mocker, "admin@example.com", "Confirm", "Confirm the game")

    handler(_make_s3_event("test-email-bucket", "admin/somefile"), None)

    reply = mock_send.call_args[0][2]
    assert "Done" not in reply
    assert "no changes made" in reply.lower()


@pytest.mark.unit
@pytest.mark.parametrize("overrides", [{"duration_hours": "null"}, {"start_time": "null"}])
def test_confirm_game_slot_treats_string_null_as_missing(mocker, overrides):
    mock_set, reply = _run_confirm_slot(mocker, {**_confirm_slot_parse(), **overrides}, _open_game())
    mock_set.assert_not_called()
    assert "start time" in reply and "number of hours" in reply
