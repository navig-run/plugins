"""The Telegram probe must never turn "switched off" into "not configured".

It must also never invent a switch. The first version reported a stored bot token as
"missing"; the second reported it as connected but recommended ``navig config set
telegram.enabled true``, a key no core path reads to start the bot. Both failures sent the
operator to fix something that was not broken.
"""

from __future__ import annotations

import navig_telegram.capabilities as caps


class _FakeTelegram:
    """The calls the probe actually makes on ``navig.telegram.config``."""

    def __init__(self, *, credentials: bool = True, logged_in: bool = True,
                 enabled: bool = True) -> None:
        self._credentials = credentials
        self._logged_in = logged_in
        self._enabled = enabled

    def have_api_credentials(self) -> bool:
        return self._credentials

    def is_logged_in(self) -> bool:
        return self._logged_in

    def is_enabled(self) -> bool:
        return self._enabled


# ── the bot ──────────────────────────────────────────────────────────────────


def test_bot_without_a_token_is_missing(monkeypatch):
    monkeypatch.setattr(caps, "_bot_token_present", lambda: False)
    row = caps._bot_identity()
    assert row["state"] == "missing"
    assert "telegram.bot_token" in row["next_step"]


def test_bot_with_a_token_is_connected(monkeypatch):
    """A stored token is the whole requirement — this machine resolves a 46-character one.

    The first version looked at ``gateway.channels.telegram`` alone (null while a token is
    stored) and reported "bot channel missing".
    """
    monkeypatch.setattr(caps, "_bot_token_present", lambda: True)
    row = caps._bot_identity()
    assert row["state"] == "connected"
    assert row["label"] == "bot"


def test_the_bot_next_step_starts_the_bot_instead_of_setting_a_dead_key(monkeypatch):
    """``telegram.enabled`` gates nothing: ``navig bot`` starts on the token alone."""
    monkeypatch.setattr(caps, "_bot_token_present", lambda: True)
    assert caps._bot_identity()["next_step"] == "navig bot --gateway"
    assert "telegram.enabled" not in caps._bot_identity()["next_step"]


def test_the_bot_note_separates_sending_from_answering(monkeypatch):
    monkeypatch.setattr(caps, "_bot_token_present", lambda: True)
    (note,) = caps._bot_notes()
    assert "answers inbound messages only while" in note
    assert "navig bot --gateway" in note


def test_no_token_means_no_bot_note(monkeypatch):
    monkeypatch.setattr(caps, "_bot_token_present", lambda: False)
    assert caps._bot_notes() == []


def test_a_token_lookup_that_raises_reads_as_no_token(monkeypatch):
    """A vanished vault engine must not raise inside ``initialize``."""
    import navig.messaging.secrets as secrets

    def _boom() -> str:
        raise RuntimeError("vault engine went away")

    monkeypatch.setattr(secrets, "resolve_telegram_bot_token", _boom)
    assert caps._bot_token_present() is False


# ── the user client ──────────────────────────────────────────────────────────


def test_logged_in_user_client_that_is_switched_off_is_connected_not_missing():
    """Credentials plus a live session, with ``telegram.user.enabled`` unset.

    This is the operator's machine: four stored identities and a working session. Calling it
    "missing" sent them back through ``navig telegram setup`` for an account they already had.
    """
    row = caps._user_identity(_FakeTelegram(enabled=False))
    assert row["state"] == "connected"
    assert row["label"] == "user client"
    assert row["next_step"] == "navig telegram dialogs"


def test_the_switched_off_flag_is_explained_as_a_status_flag_not_a_gate():
    (note,) = caps._toggle_notes(_FakeTelegram(enabled=False))
    assert "no command in this version reads it" in note
    assert "telegram.user.enabled" in note


def test_no_toggle_note_when_the_flag_is_already_on():
    assert caps._toggle_notes(_FakeTelegram(enabled=True)) == []


def test_user_client_without_credentials_is_missing():
    row = caps._user_identity(_FakeTelegram(credentials=False))
    assert row["state"] == "missing"
    assert row["next_step"] == "navig telegram setup"


def test_user_client_without_a_session_is_missing():
    row = caps._user_identity(_FakeTelegram(logged_in=False))
    assert row["state"] == "missing"
    assert row["next_step"] == "navig telegram login"


# ── identities stored in config ──────────────────────────────────────────────


def test_identity_notes_count_stored_identities(monkeypatch):
    monkeypatch.setattr(caps, "_stored_accounts", lambda: {
        "alpha": {"session_file": "/x"},
        "beta": {"session_file": "/y"},
        "gamma": {},
        "delta": {},
    })
    monkeypatch.setattr(caps, "_session_file_present",
                        lambda row: bool(row.get("session_file")))
    (note,) = caps._identity_notes()
    assert "4 Telegram identity(ies)" in note
    assert "2 of them have an on-disk session file" in note
    assert "alpha" in note


def test_no_stored_identities_means_no_note(monkeypatch):
    monkeypatch.setattr(caps, "_stored_accounts", lambda: {})
    assert caps._identity_notes() == []


def test_a_session_path_is_never_returned(monkeypatch):
    monkeypatch.setattr(caps, "_stored_accounts", lambda: {
        "alpha": {"session_file": "/secret/path/alpha.session"},
    })
    monkeypatch.setattr(caps, "_session_file_present", lambda row: True)
    note = caps._identity_notes()[0]
    assert "secret" not in note
    assert ".session" not in note


# ── probe() ──────────────────────────────────────────────────────────────────


def test_probe_reports_both_identities(monkeypatch):
    import navig.telegram.config as tg

    monkeypatch.setattr(tg, "vault_unavailable_reason", lambda: None)
    monkeypatch.setattr(tg, "have_api_credentials", lambda: True)
    monkeypatch.setattr(tg, "is_logged_in", lambda: True)
    monkeypatch.setattr(tg, "is_enabled", lambda: False)
    monkeypatch.setattr(caps, "_bot_token_present", lambda: True)
    monkeypatch.setattr(caps, "_bot_notes", lambda: ["a bot note"])
    monkeypatch.setattr(caps, "_toggle_notes", lambda _tg: ["a toggle note"])
    monkeypatch.setattr(caps, "_identity_notes", lambda: ["an identity note"])

    payload = caps.probe()
    assert [row["provider"] for row in payload["accounts"]] == ["telegram-bot", "telegram"]
    assert payload["notes"] == ["a bot note", "a toggle note", "an identity note"]


def test_an_unreadable_vault_is_unknown_not_missing(monkeypatch):
    import navig.telegram.config as tg

    monkeypatch.setattr(tg, "vault_unavailable_reason", lambda: "vault plugin missing")
    payload = caps.probe()
    assert payload["accounts"][0]["state"] == "unknown"
    assert "could not be read" in payload["notes"][0]
