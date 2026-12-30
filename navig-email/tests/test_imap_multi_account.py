"""Several Gmail boxes in one vault: add, select, default, remove — never replace.

The regression this guards is silent: before multi-account support, connecting a second
Gmail overwrote the first credential. These tests use a fake vault so the storage contract
(one entry per address, one default) is pinned without touching the operator's real one.
"""

from __future__ import annotations

import pytest

from navig_email import imap_account


class _Info:
    def __init__(self, credential_id: str, label: str, metadata: dict) -> None:
        self.id = credential_id
        self.label = label
        self.metadata = dict(metadata)
        self.provider = imap_account.PROVIDER


class _Credential:
    def __init__(self, credential_id: str, data: dict) -> None:
        self.id = credential_id
        self.data = dict(data)


class FakeVault:
    """The slice of navig-vault ``imap_account`` uses."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self._next = 0

    def list_creds(self, provider=None, profile_id=None, enabled_only=False):  # noqa: ANN001, ANN201
        return [
            _Info(cid, item.get("label", ""), item.get("metadata", {}))
            for cid, item in self.items.items()
            if provider is None or item.get("provider") == provider
        ]

    def get_by_id(self, credential_id: str, caller: str = "unknown"):  # noqa: ANN001, ANN201
        item = self.items.get(credential_id)
        return _Credential(credential_id, item.get("data", {})) if item else None

    def get(self, provider, caller: str = "unknown"):  # noqa: ANN001, ANN201
        for cid, item in self.items.items():
            if item.get("provider") == provider:
                return _Credential(cid, item.get("data", {}))
        return None

    def add(self, provider, credential_type="generic", data=None, profile_id="default",  # noqa: ANN001, ANN201
            label=None, metadata=None) -> str:
        # The real vault keeps ONE credential per provider: adding again replaces it.
        for cid, item in self.items.items():
            if item.get("provider") == provider:
                item["data"] = dict(data or {})
                item["label"] = label or item.get("label", "")
                item["metadata"] = dict(metadata or {})
                return cid
        self._next += 1
        cid = f"cred-{self._next}"
        self.items[cid] = {
            "provider": provider,
            "data": dict(data or {}),
            "label": label or "",
            "metadata": dict(metadata or {}),
        }
        return cid

    def update(self, credential_id, data=None, label=None, metadata=None):  # noqa: ANN001, ANN201
        item = self.items.get(credential_id)
        if item is None:
            return False
        if data is not None:
            item["data"] = dict(data)
        if label is not None:
            item["label"] = label
        if metadata is not None:
            item["metadata"] = dict(metadata)
        return True

    def delete(self, credential_id) -> bool:  # noqa: ANN001
        return self.items.pop(credential_id, None) is not None


@pytest.fixture
def vault(monkeypatch):
    fake = FakeVault()
    monkeypatch.setattr(imap_account, "_vault", lambda: fake)
    monkeypatch.delenv(imap_account.ENV_USER, raising=False)
    monkeypatch.delenv(imap_account.ENV_PASSWORD, raising=False)
    return fake


def test_the_first_account_saved_is_the_default(vault) -> None:
    imap_account.save("work@example.com", "abcd efgh ijkl mnop")
    assert imap_account.load() == ("work@example.com", "abcdefghijklmnop")
    assert imap_account.default_account() == "work@example.com"


def test_a_second_account_does_not_replace_the_first(vault) -> None:
    imap_account.save("work@example.com", "aaaa aaaa aaaa aaaa")
    imap_account.save("money@example.com", "bbbb bbbb bbbb bbbb")
    assert imap_account.load() == ("work@example.com", "aaaaaaaaaaaaaaaa")
    assert imap_account.load("money@example.com") == ("money@example.com", "bbbbbbbbbbbbbbbb")
    assert imap_account.accounts() == ["work@example.com", "money@example.com"]


def test_third_account_and_default_switch(vault) -> None:
    for address in ("work@example.com", "money@example.com", "private@example.com"):
        imap_account.save(address, "cccc cccc cccc cccc")
    assert imap_account.accounts()[0] == "work@example.com"
    assert imap_account.set_default("private@example.com") is True
    assert imap_account.default_account() == "private@example.com"
    assert imap_account.accounts()[0] == "private@example.com"
    assert imap_account.load("money@example.com") is not None


def test_reconnecting_an_existing_account_updates_it_in_place(vault) -> None:
    imap_account.save("work@example.com", "oldoldoldoldold")
    imap_account.save("work@example.com", "newnewnewnewnew")
    assert len(vault.items) == 1
    assert imap_account.load() == ("work@example.com", "newnewnewnewnew")


def test_removing_one_account_promotes_the_other(vault) -> None:
    imap_account.save("work@example.com", "aaaaaaaaaaaaaaaa")
    imap_account.save("private@example.com", "bbbbbbbbbbbbbbbb")
    assert imap_account.remove("work@example.com") == 1
    assert imap_account.accounts() == ["private@example.com"]
    assert imap_account.default_account() == "private@example.com"


def test_unknown_account_loads_nothing(vault) -> None:
    imap_account.save("work@example.com", "aaaaaaaaaaaaaaaa")
    assert imap_account.load("nobody@gmail.com") is None


def test_an_environment_pair_wins_for_that_address(vault, monkeypatch) -> None:
    imap_account.save("work@example.com", "aaaaaaaaaaaaaaaa")
    monkeypatch.setenv(imap_account.ENV_USER, "ci@gmail.com")
    monkeypatch.setenv(imap_account.ENV_PASSWORD, "eeee eeee eeee eeee")
    assert imap_account.load("ci@gmail.com") == ("ci@gmail.com", "eeeeeeeeeeeeeeee")
    assert imap_account.load() == ("ci@gmail.com", "eeeeeeeeeeeeeeee")
    assert "ci@gmail.com" in imap_account.accounts()


def test_a_legacy_single_credential_is_the_default(vault) -> None:
    vault.add(
        provider=imap_account.PROVIDER,
        credential_type="email",
        data={"user": "legacy@example.com", "password": "llll llll llll llll"},
    )
    assert imap_account.load() == ("legacy@example.com", "llllllllllllllll")
    assert imap_account.accounts() == ["legacy@example.com"]
