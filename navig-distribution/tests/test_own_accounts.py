"""A project's own accounts: owned channels, the account they post as, and who may use them."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

from navig_distribution import research, seed, service, social_bridge
from navig_distribution.store import DistributionStore

OWN = ("schema-telegram", "schema-instagram", "schema-facebook",
       "schema-youtube", "schema-tiktok", "schema-vk")


def _store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


def test_schema_owns_its_accounts_and_no_other_project_may_use_them(tmp_path):
    store = _store(tmp_path)
    for cid in OWN:
        channel = store.get_channel(cid)
        assert channel and channel["owner_project"] == "schema", cid
        assert store.get_project_channel("schema", cid)["eligibility"] != "ineligible", cid
        other = store.get_project_channel("navig", cid)
        assert other["eligibility"] == "ineligible", cid
        assert any("schema's own account" in e for e in other["exclusions"]), other["exclusions"]


def test_only_the_api_backed_accounts_route_to_social(tmp_path):
    store = _store(tmp_path)
    routes = {cid: service.social_provider_for(store.get_channel(cid)) for cid in OWN}
    assert routes == {"schema-telegram": "telegram", "schema-instagram": "instagram",
                      "schema-facebook": "facebook", "schema-youtube": None,
                      "schema-tiktok": None, "schema-vk": None}


def test_the_contract_ties_ownership_to_own_account_channels():
    base = next(r for r in seed._read("channels.json") if r["id"] == "schema-instagram")
    assert research.validate(base) == []
    assert any("must name its ownerProject" in e
               for e in research.validate({**base, "ownerProject": None}))
    assert any("only for submissionType 'own-account'" in e
               for e in research.validate({**base, "submissionType": "self-serve-form"}))
    assert any("ownerProject must be a project id slug" in e
               for e in research.validate({**base, "ownerProject": "Not A Slug"}))


def test_a_v2_database_gains_the_own_account_columns_and_keeps_its_rows(tmp_path):
    # A real store taken back to v2: the three columns dropped, the version rewound.
    path = tmp_path / "distribution.db"
    store = _store(tmp_path)
    before = store.count_channels()
    del store
    conn = sqlite3.connect(path)
    for column in ("owner_project", "social_account", "social_target"):
        conn.execute(f"ALTER TABLE channels DROP COLUMN {column}")
    conn.execute("UPDATE schema_version SET version = 2")
    conn.commit()
    conn.close()

    migrated = DistributionStore(path)  # construction runs v2 → v3
    conn = sqlite3.connect(path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(channels)")}
    version = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()[0]
    conn.close()
    assert {"owner_project", "social_account", "social_target"} <= columns
    assert version == DistributionStore.SCHEMA_VERSION
    assert migrated.count_channels() == before, "a migration never drops rows"
    assert migrated.get_channel("schema-instagram")["owner_project"] is None, (
        "an upgraded install learns ownership from the import, not from the migration")


def _fake_social(monkeypatch, *, provider: str, multi_account: bool, linked):
    captured: dict = {}
    flag = multi_account

    class FakePublisher:
        name = provider
        supports_media = True
        char_limit = 5000
        multi_account = flag

        async def publish(self, target, post):
            captured["target"] = target
            return SimpleNamespace(ok=True, url="https://social.test/1", id="1",
                                   error=None, requires_auth=False)

    registry = SimpleNamespace(get=lambda name: FakePublisher() if name == provider else None)
    monkeypatch.setattr("navig_social.social.registry.get_publisher_registry", lambda: registry)
    rows = [{"id": i, "label": label, "default": d} for i, label, d in linked]
    default = next((r["id"] for r in rows if r["default"]), "")
    monkeypatch.setattr("navig_social.social.accounts.list_accounts", lambda name: rows)
    monkeypatch.setattr("navig_social.social.accounts.default_id", lambda name: default)
    return captured


def _publish(store, cid, identity=None):
    return social_bridge.publish_to_social(
        content={"meta": {"media": [{"url": "https://schema.cx/a.png"}]}}, body="dispatch",
        channel=store.get_channel(cid), identity=identity or {}, destination="https://schema.cx/")


def test_an_owned_channel_posts_as_its_own_account(tmp_path, monkeypatch):
    store = _store(tmp_path)
    captured = _fake_social(monkeypatch, provider="instagram", multi_account=True,
                            linked=[("17842", "@cybesis", True), ("17841", "@sch8ma", False)])
    receipt = _publish(store, "schema-instagram")
    assert receipt["ok"] is True and captured["target"] == "@17841"
    assert receipt["identity_account"] == "@sch8ma"


def test_an_owned_channel_whose_account_is_not_connected_is_blocked(tmp_path, monkeypatch):
    store = _store(tmp_path)
    captured = _fake_social(monkeypatch, provider="instagram", multi_account=True,
                            linked=[("17842", "@cybesis", True), ("17843", "@cxemax", False)])
    receipt = _publish(store, "schema-instagram")
    assert receipt["ok"] is False and receipt["blocked"] is True
    assert "not connected" in receipt["error"] and "@cxemax" in receipt["error"]
    assert "target" not in captured, "never post through another account"


def test_an_identity_that_contradicts_the_channel_account_is_blocked(tmp_path, monkeypatch):
    store = _store(tmp_path)
    captured = _fake_social(monkeypatch, provider="instagram", multi_account=True,
                            linked=[("17841", "@sch8ma", True)])
    receipt = _publish(store, "schema-instagram", identity={"account_ref": "@cybesis"})
    assert receipt["blocked"] is True and "bound to '@cybesis'" in receipt["error"]
    assert "target" not in captured


def test_the_owned_telegram_channel_targets_its_own_chat(tmp_path, monkeypatch):
    store = _store(tmp_path)
    captured = _fake_social(monkeypatch, provider="telegram", multi_account=False,
                            linked=[("", "", True)])
    receipt = _publish(store, "schema-telegram")
    assert receipt["ok"] is True and captured["target"] == "@sch8ma"
