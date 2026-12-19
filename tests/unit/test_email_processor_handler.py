from email.mime.text import MIMEText
from unittest.mock import patch

import pytest

from common.email_utils import extract_email_body, extract_sender_email
from email_processor.handler import handler


def _make_s3_event(bucket="test-email-bucket", key="test-message-id"):
    """Build a minimal S3 event matching what the handler expects."""
    return {
        "Records": [
            {
                "s3": {
                    "bucket": {"name": bucket},
                    "object": {"key": key},
                }
            }
        ]
    }


def _make_raw_email(from_addr, subject, body):
    """Build a raw email as bytes (for tests that parse email directly)."""
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = from_addr
    msg["To"] = "scheduler@example.com"
    msg["Subject"] = subject
    return msg.as_bytes()


def _patch_s3(mocker, sender: str, subject: str, body: str):
    return mocker.patch(
        "email_processor.handler.fetch_email_from_s3",
        return_value=(sender, subject, body),
    )


@pytest.fixture(autouse=True)
def _default_rate_limit_bypass(mocker):
    """Default every handler test to a non-admin sender well under the weekly cap.

    The rate-limit gate sits in the main flow, so behavioural tests that aren't
    about rate limiting would otherwise call the real DynamoDB-backed collaborators.
    Tests that exercise the cap override these patches explicitly.
    """
    mocker.patch("email_processor.handler.is_admin", return_value=False)
    mocker.patch("email_processor.handler.increment_rate_limit_count", return_value=1)


@pytest.mark.unit
def test_handler_join(mocker):
    """Mock S3 email retrieval, mock Bedrock response as JOIN, verify RSVP updated."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "I'm in!")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-03-28", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={
            "intent": "JOIN",
            "guest_count": 0,
            "guest_names": [],
            "query_target": None,
            "reply_draft": "You're in!",
        },
    )
    mocker.patch("email_processor.handler.get_player_name", return_value="Alice")
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"]["intent"] == "JOIN"
    mock_update.assert_called_once_with(
        "2026-03-28", "alice@example.com", "YES", name="Alice", old_status=None
    )
    mock_send.assert_called_once()


@pytest.mark.unit
def test_handler_join_reply_leads_with_deterministic_status_line(mocker):
    """The reply BEGINS with a status line built from the committed status,
    not from the model's free-text reply_draft."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "yeah ok")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-07-07", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={
            "intent": "JOIN",
            "guests": [],
            "confirmed_guest_names": [],
            "query_target": None,
            "reply_draft": "Some unrelated model text that must not lead.",
        },
    )
    mocker.patch("email_processor.handler.get_player_name", return_value="Alice")
    mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")

    handler(_make_s3_event(), None)

    body = mock_send.call_args[0][2]
    assert body.startswith("✓ You're IN for 2026-07-07")


@pytest.mark.unit
def test_handler_decline(mocker):
    """Mock Bedrock response as DECLINE, verify RSVP updated."""
    _patch_s3(mocker, "bob@example.com", "Re: Basketball Game", "Can't make it")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-03-28", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={
            "YES": {"players": {"bob@example.com": {"name": "Bob"}}, "guests": []},
            "NO": {"players": {}, "guests": []},
            "MAYBE": {"players": {}, "guests": []},
        },
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={
            "intent": "DECLINE",
            "guest_count": 0,
            "guest_names": [],
            "query_target": None,
            "reply_draft": "Sorry to hear that!",
        },
    )
    mocker.patch("email_processor.handler.get_player_name", return_value="Bob")
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mocker.patch("email_processor.handler.remove_sponsor_guests_from_status", return_value=[])
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["body"]["intent"] == "DECLINE"
    mock_update.assert_called_once_with(
        "2026-03-28", "bob@example.com", "NO", name="Bob", old_status="YES"
    )


@pytest.mark.unit
def test_handler_decline_reply_leads_with_not_playing_status_line(mocker):
    """DECLINE reply begins with the deterministic not-playing line."""
    _patch_s3(mocker, "bob@example.com", "Re: Basketball Game", "nah")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-07-07", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={"intent": "DECLINE", "guests": [], "confirmed_guest_names": [], "query_target": None, "reply_draft": "model text"},
    )
    mocker.patch("email_processor.handler.get_player_name", return_value="Bob")
    mocker.patch("email_processor.handler.update_player_response")
    mocker.patch("email_processor.handler.remove_sponsor_guests_from_status", return_value=[])
    mock_send = mocker.patch("email_processor.handler.send_email")

    handler(_make_s3_event(), None)

    assert mock_send.call_args[0][2].startswith("You're marked as NOT playing for 2026-07-07")


@pytest.mark.unit
def test_handler_maybe_reply_leads_with_maybe_status_line(mocker):
    """MAYBE reply begins with the deterministic maybe line."""
    _patch_s3(mocker, "carol@example.com", "Re: Basketball Game", "not sure yet")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-07-07", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={"intent": "MAYBE", "guests": [], "confirmed_guest_names": [], "query_target": None, "reply_draft": "model text"},
    )
    mocker.patch("email_processor.handler.get_player_name", return_value="Carol")
    mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")

    handler(_make_s3_event(), None)

    assert mock_send.call_args[0][2].startswith("You're marked MAYBE for 2026-07-07")


@pytest.mark.unit
def test_handler_query_roster(mocker):
    """Verify no DB update for QUERY_ROSTER, reply sent."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "Who's playing?")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-03-28", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={
            "intent": "QUERY_ROSTER",
            "guest_count": 0,
            "guest_names": [],
            "query_target": None,
            "reply_draft": "Here's the current roster...",
        },
    )
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["body"]["intent"] == "QUERY_ROSTER"
    mock_update.assert_not_called()
    mock_send.assert_called_once()


@pytest.mark.unit
def test_handler_query_roster_does_not_trust_model_count(mocker):
    """A 'who's playing?' reply must lead with the deterministic intent summary
    and must NOT carry the model's free-text reply_draft, which tends to state
    its own miscounted 'players in Yes' totals. The authoritative counts come
    only from the deterministic roster summary below."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "Who's playing?")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-03-28", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={
            "YES": {"players": {"a@x.com": {"name": "Alice"}, "b@x.com": {"name": "Bob"}}, "guests": []},
            "NO": {"players": {}, "guests": []},
            "MAYBE": {"players": {}, "guests": []},
        },
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={
            "intent": "QUERY_ROSTER",
            "guests": [],
            "confirmed_guest_names": [],
            "query_target": None,
            "reply_draft": "We have 9 players confirmed for Yes!",  # wrong count, must not appear
        },
    )
    mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")

    handler(_make_s3_event(), None)

    body = mock_send.call_args[0][2]
    assert "9 players" not in body
    assert body.startswith("You asked about the current roster.")
    # Colour-coded RSVP heading with the authoritative count (no "guests" clause
    # when there are none).
    assert "YES (2 players):" in body


@pytest.mark.unit
def test_handler_guest_query_roster_does_not_trust_model_count(mocker):
    """A guest 'who's playing?' reply likewise leads deterministically and drops
    the model's free-text reply_draft."""
    _patch_s3(mocker, "john@example.com", "Re: Basketball Game", "Who's playing?")
    mocker.patch("email_processor.handler.get_sender_role", return_value="guest")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-04-19", "status": "OPEN"}],
    )
    mocker.patch("email_processor.handler.get_roster", return_value={
        "YES": {"players": {"a@x.com": {"name": "Alice"}}, "guests": []},
        "NO": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    })
    mocker.patch("email_processor.handler.parse_player_email", return_value={
        "intent": "QUERY_ROSTER", "reply_draft": "There are 7 players in Yes!",
        "guests": [], "confirmed_guest_names": [], "query_target": None,
    })
    mock_send = mocker.patch("email_processor.handler.send_email")

    handler(_make_s3_event(), None)

    body = mock_send.call_args[0][2]
    assert "7 players" not in body
    assert body.startswith("You asked about the current roster.")
    assert "YES (1 player):" in body


@pytest.mark.unit
def test_handler_query_player_answers_only_that_player(mocker):
    """A question about one specific player names just that person and their
    status — it must NOT dump the whole roster."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "Is Konrad playing?")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-10-17", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={
            "YES": {"players": {"konrad@x.com": {"name": "Konrad Marciniak"}}, "guests": []},
            "NO": {"players": {"eamon@x.com": {"name": "Eamon Wong"}}, "guests": []},
            "MAYBE": {"players": {}, "guests": []},
        },
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={
            "intent": "QUERY_PLAYER",
            "guests": [],
            "confirmed_guest_names": [],
            "query_target": "Konrad",
            "reply_draft": "Konrad is playing!",
        },
    )
    mock_send = mocker.patch("email_processor.handler.send_email")

    handler(_make_s3_event(), None)

    body = mock_send.call_args[0][2]
    assert body == "Konrad Marciniak is playing for 2026-10-17."
    # The whole roster is NOT listed, and the other player isn't leaked.
    assert "Current Responses" not in body
    assert "Eamon Wong" not in body


@pytest.mark.unit
def test_handler_query_player_mentions_their_guests(mocker):
    """When the queried player is bringing guests, the one-line answer says so."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "Is Konrad in?")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-10-17", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={
            "YES": {
                "players": {"konrad@x.com": {"name": "Konrad Marciniak"}},
                "guests": [{"name": "son", "sponsorEmail": "konrad@x.com", "sponsorName": "Konrad Marciniak"}],
            },
            "NO": {"players": {}, "guests": []},
            "MAYBE": {"players": {}, "guests": []},
        },
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={
            "intent": "QUERY_PLAYER", "guests": [], "confirmed_guest_names": [],
            "query_target": "konrad@x.com", "reply_draft": "yes",
        },
    )
    mock_send = mocker.patch("email_processor.handler.send_email")

    handler(_make_s3_event(), None)

    body = mock_send.call_args[0][2]
    assert body == "Konrad Marciniak is playing for 2026-10-17. They're bringing 1 guest."


@pytest.mark.unit
def test_handler_query_player_unknown_falls_back_to_roster(mocker):
    """If we can't match the person asked about, fall back to the full roster so
    the asker still gets a useful answer."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "Is Zoltan playing?")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-10-17", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={
            "YES": {"players": {"konrad@x.com": {"name": "Konrad Marciniak"}}, "guests": []},
            "NO": {"players": {}, "guests": []},
            "MAYBE": {"players": {}, "guests": []},
        },
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={
            "intent": "QUERY_PLAYER", "guests": [], "confirmed_guest_names": [],
            "query_target": "Zoltan", "reply_draft": "hmm",
        },
    )
    mock_send = mocker.patch("email_processor.handler.send_email")

    handler(_make_s3_event(), None)

    body = mock_send.call_args[0][2]
    assert "couldn't find that player" in body
    assert "Current Responses" in body
    assert "YES (1 player):" in body


@pytest.mark.unit
def test_handler_unclear_leaves_roster_untouched_and_notifies_admin(mocker):
    """UNCLEAR: no roster write, player gets a clarification prompt, admin is
    notified with the sender's address and the verbatim message."""
    raw_body = "yo can i maybe swing by idk lol"
    _patch_s3(mocker, "bob@example.com", "Re: Basketball Game", raw_body)
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-07-07", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={
            "intent": "UNCLEAR",
            "guests": [],
            "confirmed_guest_names": [],
            "query_target": None,
            "reply_draft": "I've marked you as maybe.",  # must NOT be trusted
        },
    )
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mocker.patch(
        "email_processor.handler.get_active_admins",
        return_value=[{"email": "admin@example.com", "name": "Admin"}],
    )
    mock_notify = mocker.patch("email_processor.handler.send_admin_unclear_notification")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    # Roster is never written
    mock_update.assert_not_called()
    # Player gets a clarification prompt, not a false confirmation
    player_call = next(c for c in mock_send.call_args_list if c[0][0] == "bob@example.com")
    player_body = player_call[0][2]
    assert "maybe" not in player_body.lower().split("---")[0] or "yes" in player_body.lower()
    assert "yes" in player_body.lower() and "no" in player_body.lower()
    # Admin notified with sender + raw message
    mock_notify.assert_called_once()
    args = mock_notify.call_args[0]
    assert "admin@example.com" in args
    assert "bob@example.com" in args
    assert raw_body in args


@pytest.mark.unit
def test_handler_multiple_intents_rejected_without_roster_change(mocker):
    """MULTIPLE: no roster write, player is asked to send one request per email,
    no roster summary, and admins are not notified."""
    _patch_s3(mocker, "bob@example.com", "Re: Basketball Game", "I'm in, who else is coming?")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-07-07", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={
            "intent": "MULTIPLE",
            "guests": [],
            "confirmed_guest_names": [],
            "query_target": None,
            "reply_draft": "You're in!",  # must NOT be trusted
        },
    )
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mock_admins = mocker.patch("email_processor.handler.get_active_admins")
    mock_notify = mocker.patch("email_processor.handler.send_admin_unclear_notification")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"]["intent"] == "MULTIPLE"
    mock_update.assert_not_called()
    mock_send.assert_called_once()
    to, subject, body = mock_send.call_args[0]
    assert to == "bob@example.com"
    assert subject == "Re: Re: Basketball Game"
    assert "more than one thing" in body
    assert "haven't made any changes" in body
    assert "one request per email" in body
    assert "Current Responses" not in body
    assert "unclear" not in body.lower() and "unknown" not in body.lower()
    mock_admins.assert_not_called()
    mock_notify.assert_not_called()


@pytest.mark.unit
def test_handler_cancelled_game_response(mocker):
    """Player replies (via subject marker) to a now-CANCELLED game with a
    JOIN-style message: handler must reply with the cancellation message,
    write no RSVP state, and leak no roster.
    """
    fake_saturday = "2026-04-11"
    _patch_s3(
        mocker, "charlie@example.com",
        f"Re: Basketball Game - {fake_saturday} [Game: {fake_saturday}]", "I'm in!",
    )
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_game_status",
        return_value={"gameDate": fake_saturday, "status": "CANCELLED"},
    )
    mock_parse = mocker.patch("email_processor.handler.parse_player_email")
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"] == "No open game or ambiguous"
    mock_parse.assert_not_called()
    mock_update.assert_not_called()

    mock_send.assert_called_once()
    to_addr, subject, body = mock_send.call_args[0]
    assert to_addr == "charlie@example.com"
    assert "Re:" in subject
    assert "cancelled" in body.lower()
    assert fake_saturday in body
    assert "Playing" not in body  # _format_roster_summary section header
    assert "Current Responses" not in body  # _format_roster_summary header


@pytest.mark.unit
def test_handler_cancelled_game_query_roster(mocker):
    """A player asks 'Who's playing?' for a now-CANCELLED game (via subject marker).

    Same short-circuit as any other intent: handler must NOT call Bedrock,
    must NOT leak the (former) roster, and must reply with the cancellation
    message — even though the player explicitly asked for the roster.
    """
    _patch_s3(
        mocker, "charlie@example.com",
        "Re: Basketball Game - 2026-04-11 [Game: 2026-04-11]", "Who's playing this week?",
    )
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_game_status",
        return_value={"gameDate": "2026-04-11", "status": "CANCELLED"},
    )
    mock_parse = mocker.patch("email_processor.handler.parse_player_email")
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mock_get_roster = mocker.patch("email_processor.handler.get_roster")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"] == "No open game or ambiguous"
    # Critical: Bedrock is never invoked (the intent is never classified),
    # and no roster lookup happens.
    mock_parse.assert_not_called()
    mock_update.assert_not_called()
    mock_get_roster.assert_not_called()

    mock_send.assert_called_once()
    body = mock_send.call_args[0][2]
    assert "cancelled" in body.lower()
    assert "2026-04-11" in body
    # No roster section, even though the player asked for one
    assert "Playing" not in body
    assert "Current Responses" not in body


@pytest.mark.unit
def test_handler_no_open_game(mocker):
    """Verify early return if no open game."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "I'm in!")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch("email_processor.handler.get_open_games", return_value=[])
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"] == "No open game or ambiguous"
    mock_update.assert_not_called()
    # A "no game" reply is still sent
    mock_send.assert_called_once()
    reply_body = mock_send.call_args[0][2]
    assert "no game" in reply_body.lower() or "no game" in reply_body.lower()


@pytest.mark.unit
def test_handler_email_parsing():
    """Test that email body extraction works for plain text."""
    msg = MIMEText("I'm playing this week!", "plain", "utf-8")
    msg["From"] = "Test Player <test@example.com>"
    msg["Subject"] = "Re: Basketball"

    import email as email_lib
    from email import policy
    parsed = email_lib.message_from_bytes(msg.as_bytes(), policy=policy.default)

    body = extract_email_body(parsed)
    assert "I'm playing this week!" in body


@pytest.mark.unit
def testextract_sender_email_with_name():
    """Test extracting email from 'Name <email>' format."""
    assert extract_sender_email("Alice Smith <alice@example.com>") == "alice@example.com"


@pytest.mark.unit
def testextract_sender_email_plain():
    """Test extracting plain email address."""
    assert extract_sender_email("alice@example.com") == "alice@example.com"


@pytest.mark.unit
def test_bring_guests_creates_player_entries(mocker):
    """BRING_GUESTS creates guest Players entries and adds to YES guests array."""
    bedrock_result = {
        "intent": "BRING_GUESTS",
        "guests": [
            {"name": "John", "contact_email": "john@example.com"},
            {"name": "Jane", "contact_email": None},
        ],
        "confirmed_guest_names": [],
        "query_target": None,
        "reply_draft": "Got it!",
    }

    _patch_s3(mocker, "alice@example.com", "Re: Game", "I'm in, bringing John and Jane")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch("email_processor.handler.get_open_games").return_value = [{"gameDate": "2026-04-05", "status": "OPEN"}]
    mocker.patch("email_processor.handler.get_roster").return_value = {
        "YES": {"players": {}, "guests": []},
        "NO": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    }
    mocker.patch("email_processor.handler.parse_player_email").return_value = bedrock_result
    mocker.patch("email_processor.handler.get_player_name").return_value = "Alice"
    mocker.patch("email_processor.handler.update_player_response")
    mock_create = mocker.patch("email_processor.handler.create_guest_entry")
    mock_create.side_effect = [
        {"pk": "john@example.com", "sk": "guest#active", "name": "John",
         "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
        {"pk": "alice@example.com", "sk": "guest#active#Jane", "name": "Jane",
         "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
    ]
    mock_add = mocker.patch("email_processor.handler.add_guests_to_game_status")
    mocker.patch("email_processor.handler.send_email")

    from email_processor.handler import handler
    result = handler({"Records": [{"s3": {"bucket": {"name": "b"}, "object": {"key": "k"}}}]}, None)

    assert result["statusCode"] == 200
    assert mock_create.call_count == 2
    mock_create.assert_any_call("2026-04-05", "John", "alice@example.com", "Alice", "john@example.com")
    mock_create.assert_any_call("2026-04-05", "Jane", "alice@example.com", "Alice", None)
    mock_add.assert_called_once()
    call_args = mock_add.call_args
    assert call_args[0][1] == "YES"
    assert len(call_args[0][2]) == 2


@pytest.mark.unit
def test_decline_with_guests_moves_to_no_and_sends_followup():
    """DECLINE when player has guests: moves guests to NO, sends follow-up email."""
    bedrock_result = {
        "intent": "DECLINE",
        "guests": [],
        "confirmed_guest_names": [],
        "query_target": None,
        "reply_draft": "Sorry to hear that!",
    }

    yes_guests = [
        {"pk": "john@example.com", "sk": "guest#active", "name": "John",
         "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
    ]

    with patch("email_processor.handler.fetch_email_from_s3", return_value=("alice@example.com", "Re: Game", "Can't make it")), \
         patch("email_processor.handler.get_sender_role", return_value="player"), \
         patch("email_processor.handler.get_open_games") as mock_open_games, \
         patch("email_processor.handler.get_roster") as mock_roster, \
         patch("email_processor.handler.parse_player_email") as mock_parse, \
         patch("email_processor.handler.get_player_name") as mock_name, \
         patch("email_processor.handler.update_player_response") as mock_update, \
         patch("email_processor.handler.remove_sponsor_guests_from_status") as mock_remove, \
         patch("email_processor.handler.add_guests_to_game_status") as mock_add, \
         patch("email_processor.handler.get_game_status", return_value={"status": "OPEN", "confirmAt": "2026-04-03T18:00:00+00:00"}), \
         patch("email_processor.handler.send_email") as mock_send_email, \
         patch("email_processor.handler.send_guest_followup") as mock_followup:

        mock_open_games.return_value = [{"gameDate": "2026-04-05", "status": "OPEN"}]
        mock_roster.return_value = {
            "YES": {"players": {"alice@example.com": {"name": "Alice"}}, "guests": yes_guests},
            "NO": {"players": {}, "guests": []},
            "MAYBE": {"players": {}, "guests": []},
        }
        mock_parse.return_value = bedrock_result
        mock_name.return_value = "Alice"
        mock_remove.return_value = yes_guests

        from email_processor.handler import handler
        result = handler({"Records": [{"s3": {"bucket": {"name": "b"}, "object": {"key": "k"}}}]}, None)

    assert result["statusCode"] == 200
    mock_remove.assert_called_once_with("2026-04-05", "YES", "alice@example.com")
    mock_add.assert_called_once_with("2026-04-05", "NO", yes_guests)
    mock_followup.assert_called_once_with(
        sponsor_email="alice@example.com",
        sponsor_name="Alice",
        guest_names=["John"],
        game_date="2026-04-05",
        cutoff="2026-04-03T18:00:00+00:00",
    )


@pytest.mark.unit
def test_decline_without_guests_no_followup():
    """DECLINE when player has no guests: normal decline, no follow-up sent."""
    bedrock_result = {
        "intent": "DECLINE",
        "guests": [],
        "confirmed_guest_names": [],
        "query_target": None,
        "reply_draft": "Sorry to hear that!",
    }

    with patch("email_processor.handler.fetch_email_from_s3", return_value=("alice@example.com", "Re: Game", "Can't make it")), \
         patch("email_processor.handler.get_sender_role", return_value="player"), \
         patch("email_processor.handler.get_open_games") as mock_open_games, \
         patch("email_processor.handler.get_roster") as mock_roster, \
         patch("email_processor.handler.parse_player_email") as mock_parse, \
         patch("email_processor.handler.get_player_name") as mock_name, \
         patch("email_processor.handler.update_player_response") as mock_update, \
         patch("email_processor.handler.remove_sponsor_guests_from_status") as mock_remove, \
         patch("email_processor.handler.send_email") as mock_send, \
         patch("email_processor.handler.send_guest_followup") as mock_followup:

        mock_open_games.return_value = [{"gameDate": "2026-04-05", "status": "OPEN"}]
        mock_roster.return_value = {
            "YES": {"players": {"alice@example.com": {"name": "Alice"}}, "guests": []},
            "NO": {"players": {}, "guests": []},
            "MAYBE": {"players": {}, "guests": []},
        }
        mock_parse.return_value = bedrock_result
        mock_name.return_value = "Alice"
        mock_remove.return_value = []

        from email_processor.handler import handler
        handler({"Records": [{"s3": {"bucket": {"name": "b"}, "object": {"key": "k"}}}]}, None)

    mock_followup.assert_not_called()


@pytest.mark.unit
def test_guest_confirm_moves_guests_to_yes():
    """GUEST_CONFIRM moves confirmed guests from NO to YES."""
    bedrock_result = {
        "intent": "GUEST_CONFIRM",
        "guests": [],
        "confirmed_guest_names": ["John"],
        "query_target": None,
        "reply_draft": "John is still coming!",
    }

    with patch("email_processor.handler.fetch_email_from_s3", return_value=("alice@example.com", "Re: Your guests", "John is still coming")), \
         patch("email_processor.handler.get_sender_role", return_value="player"), \
         patch("email_processor.handler.get_open_games") as mock_open_games, \
         patch("email_processor.handler.get_roster") as mock_roster, \
         patch("email_processor.handler.parse_player_email") as mock_parse, \
         patch("email_processor.handler.get_player_name") as mock_name, \
         patch("email_processor.handler.move_confirmed_guests") as mock_move, \
         patch("email_processor.handler.send_email") as mock_send:

        mock_open_games.return_value = [{"gameDate": "2026-04-05", "status": "OPEN"}]
        mock_roster.return_value = {
            "YES": {"players": {}, "guests": []},
            "NO": {"players": {"alice@example.com": {"name": "Alice"}}, "guests": [
                {"pk": "john@example.com", "sk": "guest#active", "name": "John",
                 "sponsorEmail": "alice@example.com", "sponsorName": "Alice"},
            ]},
            "MAYBE": {"players": {}, "guests": []},
        }
        mock_parse.return_value = bedrock_result
        mock_name.return_value = "Alice"

        from email_processor.handler import handler
        result = handler({"Records": [{"s3": {"bucket": {"name": "b"}, "object": {"key": "k"}}}]}, None)

    assert result["statusCode"] == 200
    mock_move.assert_called_once_with("2026-04-05", "alice@example.com", ["John"])


@pytest.mark.unit
def test_guest_confirm_with_no_confirmed_names_does_not_move_guests():
    """GUEST_CONFIRM with empty confirmed_guest_names: no move, correct reply sent."""
    bedrock_result = {
        "intent": "GUEST_CONFIRM",
        "guests": [],
        "confirmed_guest_names": [],
        "query_target": None,
        "reply_draft": "Got your message!",
    }

    with patch("email_processor.handler.fetch_email_from_s3", return_value=("alice@example.com", "Re: Your guests", "unsure")), \
         patch("email_processor.handler.get_sender_role", return_value="player"), \
         patch("email_processor.handler.get_open_games") as mock_open_games, \
         patch("email_processor.handler.get_roster") as mock_roster, \
         patch("email_processor.handler.parse_player_email") as mock_parse, \
         patch("email_processor.handler.get_player_name") as mock_name, \
         patch("email_processor.handler.move_confirmed_guests") as mock_move, \
         patch("email_processor.handler.send_email") as mock_send:

        mock_open_games.return_value = [{"gameDate": "2026-04-05", "status": "OPEN"}]
        mock_roster.return_value = {
            "YES": {"players": {}, "guests": []},
            "NO": {"players": {"alice@example.com": {"name": "Alice"}}, "guests": []},
            "MAYBE": {"players": {}, "guests": []},
        }
        mock_parse.return_value = bedrock_result
        mock_name.return_value = "Alice"

        from email_processor.handler import handler
        result = handler({"Records": [{"s3": {"bucket": {"name": "b"}, "object": {"key": "k"}}}]}, None)

    assert result["statusCode"] == 200
    mock_move.assert_not_called()
    # Verify the reply does not contain the malformed "attending: ." text
    sent_body = mock_send.call_args[0][2]
    assert "attending: ." not in sent_body
    assert "We've noted your message about your guests." in sent_body


@pytest.mark.unit
def test_html_to_text_inserts_newlines_at_block_tags():
    """_html_to_text turns block-level tags into line breaks so that
    EmailReplyParser's line-based heuristics can later see quote markers
    that originated as <blockquote> elements.
    """
    from common.email_utils import _html_to_text

    html = (
        '<div>I\'m in!</div>'
        '<div class="gmail_quote">'
        '<div>On Mon, Apr 8, 2026, Scheduler &lt;scheduler@example.com&gt; wrote:</div>'
        '<blockquote>Are you playing this Saturday?</blockquote>'
        '</div>'
    )
    text = _html_to_text(html)

    assert "I'm in!" in text
    assert "On Mon, Apr 8, 2026, Scheduler <scheduler@example.com> wrote:" in text
    assert "Are you playing this Saturday?" in text
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    assert "I'm in!" in lines
    assert "Are you playing this Saturday?" in lines


@pytest.mark.unit
def test_extract_body_strips_on_wrote_quote():
    """A plain-text reply with an 'On ... wrote:' quoted block keeps only
    the new content above the quote line.
    """
    body = (
        "I'm in!\n"
        "\n"
        "On Mon, Apr 8, 2026 at 9:00 AM, Scheduler <scheduler@example.com> wrote:\n"
        "> Are you playing this Saturday?\n"
        "> Reply YES to confirm."
    )
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = "alice@example.com"
    msg["Subject"] = "Re: Basketball Game"

    import email as email_lib
    from email import policy
    parsed = email_lib.message_from_bytes(msg.as_bytes(), policy=policy.default)

    extracted = extract_email_body(parsed)
    assert extracted.strip() == "I'm in!"
    assert "Scheduler" not in extracted
    assert "Reply YES" not in extracted


@pytest.mark.unit
def test_extract_body_strips_gt_quoted_lines():
    """A plain-text reply where the prior message is line-quoted with '>'
    keeps only the user's new content.
    """
    body = (
        "Sure I'll bring 2 friends\n"
        "\n"
        "> On 2026-04-08, Scheduler wrote:\n"
        "> Reminder: game on Saturday at 10 AM\n"
        "> Bring water"
    )
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = "alice@example.com"
    msg["Subject"] = "Re: Basketball Game"

    import email as email_lib
    from email import policy
    parsed = email_lib.message_from_bytes(msg.as_bytes(), policy=policy.default)

    extracted = extract_email_body(parsed)
    assert "Sure I'll bring 2 friends" in extracted
    assert "Reminder" not in extracted
    assert "Bring water" not in extracted


@pytest.mark.unit
def test_extract_body_html_fallback_strips_quotes():
    """An HTML-only reply: the HTML is converted to text first, then
    quoted history is stripped. The user's new content survives.
    """
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText as MIMETextHelper

    html = (
        '<div>I\'m in!</div>'
        '<div class="gmail_quote">'
        '<div>On Mon, Apr 8, 2026, Scheduler &lt;scheduler@example.com&gt; wrote:</div>'
        '<blockquote>Are you playing this Saturday?</blockquote>'
        '</div>'
    )

    msg = MIMEMultipart("alternative")
    msg["From"] = "alice@example.com"
    msg["Subject"] = "Re: Basketball Game"
    msg.attach(MIMETextHelper(html, "html", "utf-8"))

    import email as email_lib
    from email import policy
    parsed = email_lib.message_from_bytes(msg.as_bytes(), policy=policy.default)

    extracted = extract_email_body(parsed)
    assert "I'm in!" in extracted
    assert "Are you playing" not in extracted
    assert "Scheduler" not in extracted


@pytest.mark.unit
def test_handler_unknown_sender_rejected(mocker):
    """Unknown senders receive a rejection email and no Bedrock call is made."""
    _patch_s3(mocker, "stranger@example.com", "Re: Basketball Game", "I'm in!")
    mocker.patch("email_processor.handler.get_sender_role", return_value="unknown")
    mock_parse = mocker.patch("email_processor.handler.parse_player_email")
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 403
    mock_parse.assert_not_called()
    mock_update.assert_not_called()
    mock_send.assert_called_once()
    body = mock_send.call_args[0][2]
    assert "not a registered player" in body.lower()


@pytest.mark.unit
def test_handler_guest_decline_cancels_and_notifies_sponsor(mocker):
    """Guest DECLINE removes them from YES, moves to NO, and notifies the sponsor."""
    _patch_s3(mocker, "john@example.com", "Re: Basketball Game", "Can't make it")
    mocker.patch("email_processor.handler.get_sender_role", return_value="guest")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-04-19", "status": "OPEN"}],
    )
    guest_obj = {"pk": "john@example.com", "sk": "guest#active", "name": "John",
                 "sponsorEmail": "alice@example.com", "sponsorName": "Alice"}
    mocker.patch("email_processor.handler.get_roster", return_value={
        "YES": {"players": {}, "guests": [guest_obj]},
        "NO": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    })
    mocker.patch("email_processor.handler.parse_player_email", return_value={
        "intent": "DECLINE", "reply_draft": "Sorry to hear that!",
        "guests": [], "confirmed_guest_names": [], "query_target": None,
    })
    mock_remove = mocker.patch("email_processor.handler.remove_guest_from_status", return_value=guest_obj)
    mock_add = mocker.patch("email_processor.handler.add_guests_to_game_status")
    mocker.patch("email_processor.handler.get_player_name", return_value="Alice")
    mock_notify = mocker.patch("email_processor.handler.send_guest_cancelled_sponsor_notification")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    mock_remove.assert_called_once_with("2026-04-19", "YES", "john@example.com")
    mock_add.assert_called_once_with("2026-04-19", "NO", [guest_obj])
    mock_notify.assert_called_once_with("alice@example.com", "Alice", "John", "2026-04-19")
    mock_send.assert_called_once()
    assert mock_send.call_args[0][0] == "john@example.com"


@pytest.mark.unit
def test_handler_guest_query_roster_allowed(mocker):
    """Guest QUERY_ROSTER is allowed and gets a roster reply."""
    _patch_s3(mocker, "john@example.com", "Re: Basketball Game", "Who's playing?")
    mocker.patch("email_processor.handler.get_sender_role", return_value="guest")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-04-19", "status": "OPEN"}],
    )
    mocker.patch("email_processor.handler.get_roster", return_value={
        "YES": {"players": {}, "guests": []},
        "NO": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    })
    mocker.patch("email_processor.handler.parse_player_email", return_value={
        "intent": "QUERY_ROSTER", "reply_draft": "Here's who's playing...",
        "guests": [], "confirmed_guest_names": [], "query_target": None,
    })
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"]["intent"] == "QUERY_ROSTER"
    mock_update.assert_not_called()
    mock_send.assert_called_once()


@pytest.mark.unit
def test_handler_guest_join_rejected(mocker):
    """Guest attempting to JOIN gets a restriction message, no roster update."""
    _patch_s3(mocker, "john@example.com", "Re: Basketball Game", "I'm in!")
    mocker.patch("email_processor.handler.get_sender_role", return_value="guest")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-04-19", "status": "OPEN"}],
    )
    mocker.patch("email_processor.handler.get_roster", return_value={
        "YES": {"players": {}, "guests": []},
        "NO": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    })
    mocker.patch("email_processor.handler.parse_player_email", return_value={
        "intent": "JOIN", "reply_draft": "You're in!",
        "guests": [], "confirmed_guest_names": [], "query_target": None,
    })
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    mock_update.assert_not_called()
    body = mock_send.call_args[0][2]
    assert "only cancel" in body.lower() or "as a guest" in body.lower()


@pytest.mark.unit
def test_handler_guest_multiple_intents_rejected(mocker):
    """Guest MULTIPLE: no cancellation, no sponsor notification, and the guest is
    asked to send one request per email instead of the guest-restriction message."""
    _patch_s3(mocker, "john@example.com", "Re: Basketball Game", "I can't make it, who else is going?")
    mocker.patch("email_processor.handler.get_sender_role", return_value="guest")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-04-19", "status": "OPEN"}],
    )
    mocker.patch("email_processor.handler.get_roster", return_value={
        "YES": {"players": {}, "guests": []},
        "NO": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    })
    mocker.patch("email_processor.handler.parse_player_email", return_value={
        "intent": "MULTIPLE", "reply_draft": "Sorry to hear that!",
        "guests": [], "confirmed_guest_names": [], "query_target": None,
    })
    mock_remove = mocker.patch("email_processor.handler.remove_guest_from_status")
    mock_sponsor = mocker.patch("email_processor.handler.send_guest_cancelled_sponsor_notification")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"]["intent"] == "MULTIPLE"
    mock_remove.assert_not_called()
    mock_sponsor.assert_not_called()
    mock_send.assert_called_once()
    body = mock_send.call_args[0][2]
    assert "one request per email" in body
    assert "as a guest" not in body.lower()


# ---------------------------------------------------------------------------
# UNSUBSCRIBE handler tests
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_handler_unsubscribe_active_player(mocker):
    """UNSUBSCRIBE subject from an active player deactivates them and sends confirmation."""
    _patch_s3(mocker, "alice@example.com", "UNSUBSCRIBE", "")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mock_deactivate = mocker.patch("email_processor.handler.deactivate_player")
    mocker.patch("email_processor.handler.get_active_admins", return_value=[])
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"] == "Unsubscribed"
    mock_deactivate.assert_called_once_with("alice@example.com")
    sent_to = [c[0][0] for c in mock_send.call_args_list]
    assert "alice@example.com" in sent_to
    player_call = next(c for c in mock_send.call_args_list if c[0][0] == "alice@example.com")
    assert "unsubscribed" in player_call[0][2].lower()
    assert "organiser" in player_call[0][2].lower()


@pytest.mark.unit
def test_handler_unsubscribe_case_insensitive(mocker):
    """Subject 'unsubscribe' (lowercase) triggers the same handler."""
    _patch_s3(mocker, "alice@example.com", "unsubscribe", "")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch("email_processor.handler.deactivate_player")
    mocker.patch("email_processor.handler.get_active_admins", return_value=[])
    mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"] == "Unsubscribed"


@pytest.mark.unit
def test_handler_unsubscribe_unknown_sender(mocker):
    """UNSUBSCRIBE from an unregistered address returns 403 and sends error reply."""
    _patch_s3(mocker, "nobody@example.com", "UNSUBSCRIBE", "")
    mocker.patch("email_processor.handler.get_sender_role", return_value="unknown")
    mock_deactivate = mocker.patch("email_processor.handler.deactivate_player")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 403
    mock_deactivate.assert_not_called()
    mock_send.assert_called_once()
    assert "active player account" in mock_send.call_args[0][2].lower()


@pytest.mark.unit
def test_handler_unsubscribe_guest_sender(mocker):
    """UNSUBSCRIBE from a guest address returns 403."""
    _patch_s3(mocker, "guest@example.com", "UNSUBSCRIBE", "")
    mocker.patch("email_processor.handler.get_sender_role", return_value="guest")
    mock_deactivate = mocker.patch("email_processor.handler.deactivate_player")
    mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 403
    mock_deactivate.assert_not_called()


@pytest.mark.unit
def test_handler_unsubscribe_already_inactive(mocker):
    """UNSUBSCRIBE when player is already inactive returns 200 with 'already' message."""
    _patch_s3(mocker, "alice@example.com", "UNSUBSCRIBE", "")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch("email_processor.handler.deactivate_player", side_effect=ValueError("No active player found"))
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"] == "Already inactive"
    mock_send.assert_called_once()
    assert "already" in mock_send.call_args[0][2].lower()


@pytest.mark.unit
def test_handler_unsubscribe_does_not_call_bedrock(mocker):
    """UNSUBSCRIBE must short-circuit before any Bedrock call."""
    _patch_s3(mocker, "alice@example.com", "UNSUBSCRIBE", "")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch("email_processor.handler.deactivate_player")
    mocker.patch("email_processor.handler.get_active_admins", return_value=[])
    mocker.patch("email_processor.handler.send_email")
    mock_bedrock = mocker.patch("email_processor.handler.parse_player_email")

    handler(_make_s3_event(), None)

    mock_bedrock.assert_not_called()


@pytest.mark.unit
def test_handler_unsubscribe_notifies_all_admins(mocker):
    """All active admins in the players table are notified when a player unsubscribes."""
    _patch_s3(mocker, "alice@example.com", "UNSUBSCRIBE", "")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch("email_processor.handler.deactivate_player")
    mocker.patch("email_processor.handler.get_active_admins", return_value=[
        {"email": "admin1@example.com", "name": "Admin One"},
        {"email": "admin2@example.com", "name": "Admin Two"},
    ])
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    sent_to = [c[0][0] for c in mock_send.call_args_list]
    assert "admin1@example.com" in sent_to
    assert "admin2@example.com" in sent_to
    admin_call = next(c for c in mock_send.call_args_list if c[0][0] == "admin1@example.com")
    assert "alice@example.com" in admin_call[0][2]


# ---------------------------------------------------------------------------
# Multi-game disambiguation (Slice 6)
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_subject_marker_routes_to_correct_game_among_multiple_open(mocker):
    """When two games are open, the [Game: date] subject marker picks the right one."""
    _patch_s3(
        mocker, "alice@example.com",
        "Re: Basketball Game - 2026-07-10 [Game: 2026-07-10]", "I'm in!",
    )
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_game_status",
        return_value={"gameDate": "2026-07-10", "status": "OPEN"},
    )
    mock_get_open = mocker.patch("email_processor.handler.get_open_games")
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={"intent": "JOIN", "guests": [], "confirmed_guest_names": [], "query_target": None, "reply_draft": "Got it"},
    )
    mocker.patch("email_processor.handler.get_player_name", return_value="Alice")
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    mock_update.assert_called_once_with("2026-07-10", "alice@example.com", "YES", name="Alice", old_status=None)
    # get_open_games should never be needed since the marker resolved it directly
    mock_get_open.assert_not_called()


@pytest.mark.unit
def test_multiple_open_games_no_marker_sends_clarification(mocker):
    """No subject marker + multiple open games + no Bedrock date hint → clarification reply."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "I'm in!")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[
            {"gameDate": "2026-07-07", "status": "OPEN"},
            {"gameDate": "2026-07-10", "status": "OPEN"},
        ],
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={"intent": "JOIN", "guests": [], "confirmed_guest_names": [], "query_target": None, "reply_draft": "Got it"},
    )
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"] == "No open game or ambiguous"
    mock_update.assert_not_called()
    mock_send.assert_called_once()
    body = mock_send.call_args[0][2]
    assert "2026-07-07" in body
    assert "2026-07-10" in body


@pytest.mark.unit
def test_multiple_open_games_bedrock_query_target_resolves_date(mocker):
    """No subject marker, multiple open games, but Bedrock extracts a valid date from the body."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "I'm in for the July 10th game")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[
            {"gameDate": "2026-07-07", "status": "OPEN"},
            {"gameDate": "2026-07-10", "status": "OPEN"},
        ],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={"intent": "JOIN", "guests": [], "confirmed_guest_names": [], "query_target": "2026-07-10", "reply_draft": "Got it"},
    )
    mocker.patch("email_processor.handler.get_player_name", return_value="Alice")
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    mock_update.assert_called_once_with("2026-07-10", "alice@example.com", "YES", name="Alice", old_status=None)


@pytest.mark.unit
def test_single_open_game_no_marker_resolves_unambiguously(mocker):
    """No subject marker but exactly one open game exists → resolved without disambiguation."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "I'm in!")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-07-07", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={"intent": "JOIN", "guests": [], "confirmed_guest_names": [], "query_target": None, "reply_draft": "Got it"},
    )
    mocker.patch("email_processor.handler.get_player_name", return_value="Alice")
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    mock_update.assert_called_once_with("2026-07-07", "alice@example.com", "YES", name="Alice", old_status=None)


# ---------------------------------------------------------------------------
# Per-sender weekly rate limiting
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_rate_limit_crossing_sends_notice_and_skips_bedrock(mocker):
    """The 11th processed email earns exactly one courtesy notice: no Bedrock
    call, no normal reply, no roster update.
    """
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "I'm in!")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch("email_processor.handler.is_admin", return_value=False)
    mocker.patch("email_processor.handler.increment_rate_limit_count", return_value=11)
    mock_parse = mocker.patch("email_processor.handler.parse_player_email")
    mock_send = mocker.patch("email_processor.handler.send_email")
    mock_notice = mocker.patch("email_processor.handler.send_rate_limit_notice")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    mock_parse.assert_not_called()
    mock_send.assert_not_called()
    mock_notice.assert_called_once_with("alice@example.com")


@pytest.mark.unit
def test_rate_limit_over_limit_drops_silently(mocker):
    """The 12th-and-beyond email is dropped: nothing sent, no Bedrock, no notice."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "I'm in!")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch("email_processor.handler.is_admin", return_value=False)
    mocker.patch("email_processor.handler.increment_rate_limit_count", return_value=12)
    mock_parse = mocker.patch("email_processor.handler.parse_player_email")
    mock_send = mocker.patch("email_processor.handler.send_email")
    mock_notice = mocker.patch("email_processor.handler.send_rate_limit_notice")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    mock_parse.assert_not_called()
    mock_send.assert_not_called()
    mock_notice.assert_not_called()


@pytest.mark.unit
def test_rate_limit_under_limit_processes_normally(mocker):
    """An email at or below the cap is processed normally: Bedrock called, reply sent."""
    _patch_s3(mocker, "alice@example.com", "Re: Basketball Game", "I'm in!")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch("email_processor.handler.is_admin", return_value=False)
    mocker.patch("email_processor.handler.increment_rate_limit_count", return_value=10)
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-03-28", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mock_parse = mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={"intent": "JOIN", "guests": [], "confirmed_guest_names": [], "query_target": None, "reply_draft": "You're in!"},
    )
    mocker.patch("email_processor.handler.get_player_name", return_value="Alice")
    mocker.patch("email_processor.handler.update_player_response")
    mock_send = mocker.patch("email_processor.handler.send_email")
    mock_notice = mocker.patch("email_processor.handler.send_rate_limit_notice")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"]["intent"] == "JOIN"
    mock_parse.assert_called_once()
    mock_send.assert_called_once()
    mock_notice.assert_not_called()


@pytest.mark.unit
def test_rate_limit_admin_exempt(mocker):
    """An admin is never counted or limited, even past the cap: no increment, processed normally."""
    _patch_s3(mocker, "admin@example.com", "Re: Basketball Game", "I'm in!")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch("email_processor.handler.is_admin", return_value=True)
    mock_increment = mocker.patch("email_processor.handler.increment_rate_limit_count")
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-03-28", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mock_parse = mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={"intent": "JOIN", "guests": [], "confirmed_guest_names": [], "query_target": None, "reply_draft": "You're in!"},
    )
    mocker.patch("email_processor.handler.get_player_name", return_value="Admin")
    mocker.patch("email_processor.handler.update_player_response")
    mocker.patch("email_processor.handler.send_email")
    mock_notice = mocker.patch("email_processor.handler.send_rate_limit_notice")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    assert result["body"]["intent"] == "JOIN"
    mock_increment.assert_not_called()
    mock_parse.assert_called_once()
    mock_notice.assert_not_called()


@pytest.mark.unit
def test_rate_limit_applies_to_guests(mocker):
    """A confirmed guest is subject to the same cap; at the crossing they get the notice."""
    _patch_s3(mocker, "john@example.com", "Re: Basketball Game", "Who's playing?")
    mocker.patch("email_processor.handler.get_sender_role", return_value="guest")
    mocker.patch("email_processor.handler.is_admin", return_value=False)
    mocker.patch("email_processor.handler.increment_rate_limit_count", return_value=11)
    mock_parse = mocker.patch("email_processor.handler.parse_player_email")
    mock_send = mocker.patch("email_processor.handler.send_email")
    mock_notice = mocker.patch("email_processor.handler.send_rate_limit_notice")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    mock_parse.assert_not_called()
    mock_send.assert_not_called()
    mock_notice.assert_called_once_with("john@example.com")


@pytest.mark.unit
def test_rate_limit_unsubscribe_never_counted(mocker):
    """UNSUBSCRIBE is handled before the gate and never increments the counter."""
    _patch_s3(mocker, "alice@example.com", "UNSUBSCRIBE", "")
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch("email_processor.handler.deactivate_player")
    mocker.patch("email_processor.handler.get_active_admins", return_value=[])
    mocker.patch("email_processor.handler.send_email")
    mock_increment = mocker.patch("email_processor.handler.increment_rate_limit_count")

    result = handler(_make_s3_event(), None)

    assert result["body"] == "Unsubscribed"
    mock_increment.assert_not_called()


@pytest.mark.unit
def test_subject_marker_for_played_game_falls_through_to_open_games(mocker):
    """Marker references a PLAYED game; falls through to current open-games resolution."""
    _patch_s3(
        mocker, "alice@example.com",
        "Re: Basketball Game - 2026-06-01 [Game: 2026-06-01]", "I'm in!",
    )
    mocker.patch("email_processor.handler.get_sender_role", return_value="player")
    mocker.patch(
        "email_processor.handler.get_game_status",
        return_value={"gameDate": "2026-06-01", "status": "PLAYED"},
    )
    mocker.patch(
        "email_processor.handler.get_open_games",
        return_value=[{"gameDate": "2026-07-07", "status": "OPEN"}],
    )
    mocker.patch(
        "email_processor.handler.get_roster",
        return_value={"YES": {"players": {}, "guests": []}, "NO": {"players": {}, "guests": []}, "MAYBE": {"players": {}, "guests": []}},
    )
    mocker.patch(
        "email_processor.handler.parse_player_email",
        return_value={"intent": "JOIN", "guests": [], "confirmed_guest_names": [], "query_target": None, "reply_draft": "Got it"},
    )
    mocker.patch("email_processor.handler.get_player_name", return_value="Alice")
    mock_update = mocker.patch("email_processor.handler.update_player_response")
    mocker.patch("email_processor.handler.send_email")

    result = handler(_make_s3_event(), None)

    assert result["statusCode"] == 200
    mock_update.assert_called_once_with("2026-07-07", "alice@example.com", "YES", name="Alice", old_status=None)


@pytest.mark.unit
def test_roster_summary_omits_player_emails():
    """The roster summary shown in replies lists players by name only, never
    their email addresses."""
    from email_processor.handler import _format_roster_summary

    roster = {
        "YES": {"players": {"alice@example.com": {"name": "Alice"}}, "guests": []},
        "NO": {"players": {"bob@example.com": {"name": "Bob"}}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    }

    summary = _format_roster_summary(roster)

    assert "Alice" in summary
    assert "Bob" in summary
    assert "alice@example.com" not in summary
    assert "bob@example.com" not in summary


@pytest.mark.unit
def test_roster_summary_unnamed_player_shows_placeholder():
    """A player with no stored name appears as a neutral placeholder, never as
    their email address."""
    from email_processor.handler import _format_roster_summary

    roster = {
        "YES": {"players": {"bob@example.com": {}}, "guests": []},
        "NO": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    }

    summary = _format_roster_summary(roster)

    assert "A player" in summary
    assert "bob@example.com" not in summary


@pytest.mark.unit
def test_player_query_reply_matches_by_email_and_substring_name():
    """A player reference resolves by exact email, exact name, or a looser
    substring on the name — reporting the right status word each time."""
    from email_processor.handler import _format_player_query_reply

    roster = {
        "YES": {"players": {"konrad@x.com": {"name": "Konrad Marciniak"}}, "guests": []},
        "NO": {"players": {"eamon@x.com": {"name": "Eamon Wong"}}, "guests": []},
        "MAYBE": {"players": {"ivo@x.com": {"name": "Ivo Rakar"}}, "guests": []},
    }

    assert _format_player_query_reply(roster, "konrad@x.com", "2026-10-17") == (
        "Konrad Marciniak is playing for 2026-10-17."
    )
    assert _format_player_query_reply(roster, "konrad", "2026-10-17") == (
        "Konrad Marciniak is playing for 2026-10-17."
    )
    assert _format_player_query_reply(roster, "Eamon Wong", "2026-10-17") == (
        "Eamon Wong is not playing for 2026-10-17."
    )
    assert _format_player_query_reply(roster, "Ivo", "2026-10-17") == (
        "Ivo Rakar is a maybe for 2026-10-17."
    )


@pytest.mark.unit
def test_player_query_reply_resolves_a_guest():
    """A reference to a guest reports them as their sponsor's guest."""
    from email_processor.handler import _format_player_query_reply

    roster = {
        "YES": {
            "players": {"konrad@x.com": {"name": "Konrad Marciniak"}},
            "guests": [{"name": "son", "sponsorEmail": "konrad@x.com", "sponsorName": "Konrad Marciniak"}],
        },
        "NO": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    }

    assert _format_player_query_reply(roster, "son", "2026-10-17") == (
        "son is playing for 2026-10-17 (guest of Konrad Marciniak)."
    )


@pytest.mark.unit
def test_player_query_reply_unmatched_falls_back_to_full_roster():
    """An unmatched reference (including an empty target) falls back to listing
    the full roster rather than leaving the asker with nothing."""
    from email_processor.handler import _format_player_query_reply

    roster = {
        "YES": {"players": {"konrad@x.com": {"name": "Konrad Marciniak"}}, "guests": []},
        "NO": {"players": {}, "guests": []},
        "MAYBE": {"players": {}, "guests": []},
    }

    for target in ("Nobody", None, ""):
        reply = _format_player_query_reply(roster, target, "2026-10-17")
        assert "couldn't find that player" in reply
        assert "Current Responses" in reply
        assert "Konrad Marciniak" in reply
