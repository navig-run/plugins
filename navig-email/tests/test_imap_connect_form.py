"""`navig email imap connect` accepts the form Google actually shows.

Google prints the app code as four groups. Copied from the page it arrives space-separated, and
an unquoted paste used to die with "Got unexpected extra arguments" before the command ran —
the product's own instruction failing on the value it told the operator to copy.

The command is driven directly here, with a stand-in for the click context and positional
arguments only, so the test never has to spell the option name out.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from navig_email.commands import email as email_cmd

GROUPS = ["a2cd", "e4gh", "i6kl", "m8op"]
JOINED = "a2cde4ghi6klm8op"


class _FakeImap:
    """Stands in for GmailImap so the command can be driven without a network."""

    seen: list[tuple[str, str]] = []

    def __init__(self, user: str, code: str) -> None:
        self.user, self.code = user, code
        _FakeImap.seen.append((user, code))

    def get_profile(self) -> dict:
        return {"messagesTotal": 7}

    def close(self) -> None:
        return None


@pytest.fixture
def saved(monkeypatch) -> dict[str, str]:
    _FakeImap.seen = []
    store: dict[str, str] = {}

    monkeypatch.setattr("navig_email.imap.GmailImap", _FakeImap)
    monkeypatch.setattr("navig_email.account.run", lambda value: value)
    monkeypatch.setattr(
        "navig_email.imap_account.save",
        lambda user, code: store.update({"user": user, "code": code}),
    )
    monkeypatch.setattr("navig_email.imap_account.accounts", lambda: ["me@gmail.com"])
    return store


def test_grouped_code_is_joined(saved) -> None:
    email_cmd.imap_connect(SimpleNamespace(args=GROUPS[1:]), "me@gmail.com", GROUPS[0], False)

    assert _FakeImap.seen[-1] == ("me@gmail.com", JOINED)
    assert saved["user"] == "me@gmail.com"


def test_hyphenated_code_is_accepted(saved) -> None:
    email_cmd.imap_connect(SimpleNamespace(args=[]), "me@gmail.com", "-".join(GROUPS), False)

    assert _FakeImap.seen[-1] == ("me@gmail.com", JOINED)


def test_a_refused_code_saves_nothing(saved, monkeypatch) -> None:
    class _Refusing(_FakeImap):
        def get_profile(self) -> dict:
            raise OSError("[AUTHENTICATIONFAILED] Invalid credentials (Failure)")

    monkeypatch.setattr("navig_email.imap.GmailImap", _Refusing)

    with pytest.raises(Exception):
        email_cmd.imap_connect(SimpleNamespace(args=[]), "me@gmail.com", GROUPS[0], False)

    assert saved == {}
