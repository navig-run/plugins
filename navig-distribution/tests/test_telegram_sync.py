"""The Telegram adapter: which session is read, and what it refuses to do.

No test here touches the network. What is pinned is the decision that matters:
a configured campaign session is used, a session without credentials is an error
rather than a silent fallback, and an empty account never guesses.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from navig_distribution import telegram_sync


@pytest.fixture()
def campaign(tmp_path, monkeypatch):
    monkeypatch.setattr(telegram_sync, "CAMPAIGN_DIR", tmp_path)
    (tmp_path / "sessions").mkdir()
    return tmp_path


def test_an_empty_account_has_no_session(campaign):
    assert telegram_sync.campaign_session("") is None


def test_a_missing_session_file_is_not_a_session(campaign):
    assert telegram_sync.campaign_session("indecline") is None


def test_a_present_session_file_is_found(campaign):
    path = campaign / "sessions" / "indecline.session"
    path.write_bytes(b"sqlite")
    assert telegram_sync.campaign_session("indecline") == path


@pytest.mark.asyncio
async def test_a_session_without_credentials_is_an_error_not_a_fallback(campaign):
    (campaign / "sessions" / "indecline.session").write_bytes(b"sqlite")
    (campaign / ".env").write_text("SOMETHING=else\n", encoding="utf-8")
    with pytest.raises(RuntimeError) as err:
        async with telegram_sync._client("indecline"):
            pass
    assert "TG_API_ID" in str(err.value)


@pytest.mark.asyncio
async def test_an_unconfigured_account_falls_back_to_the_core_client(campaign, monkeypatch):
    import navig.telegram.user_client as core_client

    used = []

    class FakeCore:
        async def __aenter__(self):
            used.append("core")
            return object()

        async def __aexit__(self, *exc):
            return None

    monkeypatch.setattr(core_client, "UserClient", FakeCore)
    async with telegram_sync._client("nobody") as client:
        assert client is not None
    assert used == ["core"]


def test_the_campaign_state_is_relative_to_the_account_not_to_this_machine():
    """The same code has to run on the outpost box, so no path may be hardcoded."""

    assert telegram_sync.CAMPAIGN_DIR == Path.home() / "campaign"
    source = Path(telegram_sync.__file__).read_text(encoding="utf-8")
    assert "C:\\" not in source and "/home/void" not in source, \
        "a machine-specific path in the sync adapter would break the other box"

