"""The RUNBOOK's honest gaps, closed — each pinned as a regression.

* module settings are read (stale window, mode ceiling, receipt mirroring);
* campaigns can be edited and retired (archived when history references them);
* scheduled publications wait for their approved time and `publish due` runs them;
* a new verification appends provenance instead of overwriting it;
* the live CDP form operator: explicit profile, no personal profile, no desktop
  screenshot as evidence, and one submission per destination at a time.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from navig_distribution import cdp_operator, research, seed, service, settings
from navig_distribution.store import DistributionStore


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


def _settings(monkeypatch, **overrides):
    values = settings.normalise(overrides)
    monkeypatch.setattr(settings, "load", lambda: dict(values))
    return values


def _approval_channel(store, channel_id="devto-community"):
    store.save_channel({**store.get_channel(channel_id), "automation_policy": "allowed",
                        "risk": "low", "verified_at": datetime.now(timezone.utc).strftime("%Y-%m-%d")})
    service.recompute_project("schema", store)


def _content(store, channel_id="devto-community", title="Scheduled slice"):
    return service.create_content({
        "project_id": "schema", "channel_id": channel_id, "title": title,
        "blocks": [
            {"kind": "headline", "text": title},
            {"kind": "paragraph", "text": (
                "A concrete paragraph about a persistent civic world on a real city map, "
                "long enough to clear the quality floor and honest about what it is.")},
            {"kind": "cta", "text": "https://schema.cx/?ref=gaps-test"},
        ],
        "meta": {"canonical_url": "https://schema.cx/?ref=gaps-test"},
    }, store)


# ── settings ────────────────────────────────────────────────────────────────

def test_settings_are_coerced_and_clamped():
    values = settings.normalise({"default_mode": "AUTO", "stale_days": "9999",
                                 "auto_mirror_receipts": "false"})
    assert values["default_mode"] == "approval", "an unknown mode never widens automation"
    assert values["stale_days"] == settings.STALE_MAX
    assert values["auto_mirror_receipts"] is False, "the string 'false' is false"
    assert settings.normalise({"stale_days": "1"})["stale_days"] == settings.STALE_MIN
    assert settings.normalise(None) == settings.DEFAULTS


def test_the_stale_window_setting_reaches_the_gate(store, monkeypatch):
    _approval_channel(store)
    old = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    store.save_channel({**store.get_channel("devto-community"), "verified_at": old})
    content = _content(store)

    _settings(monkeypatch, stale_days=120)
    loose = service.prepare_publication({"project_id": "schema", "channel_id": "devto-community",
                                         "content_id": content["id"], "identity_id": "world-schema"},
                                        store)
    assert not any("verified 30 days ago" in b["detail"] for b in loose["gate"]["blockers"])

    _settings(monkeypatch, stale_days=14)
    strict = service.prepare_publication({"project_id": "schema", "channel_id": "devto-community",
                                          "content_id": _content(store, title="Strict window")["id"],
                                          "identity_id": "world-schema"}, store)
    assert any("limit 14" in b["detail"] for b in strict["gate"]["blockers"])


def test_the_manual_only_setting_lowers_the_mode(store, monkeypatch):
    _approval_channel(store)
    _settings(monkeypatch, default_mode="manual")
    prepared = service.prepare_publication({
        "project_id": "schema", "channel_id": "devto-community",
        "content_id": _content(store)["id"], "identity_id": "world-schema"}, store)
    assert prepared["publication"]["mode"] == "manual"


def test_receipt_mirroring_follows_its_toggle(store, monkeypatch):
    _approval_channel(store)
    calls: list = []
    import navig_distribution.social_bridge as bridge

    monkeypatch.setattr(bridge, "mirror_receipt", lambda pub, result: calls.append(result))
    _settings(monkeypatch, auto_mirror_receipts=False)
    pub = service.prepare_publication({
        "project_id": "schema", "channel_id": "devto-community",
        "content_id": _content(store)["id"], "identity_id": "world-schema"}, store)["publication"]
    service.approve_publication(pub["id"], by="tests", store=store)
    service.publish(pub["id"], store=store,
                    social_publish=lambda **kw: {"ok": True, "url": "https://dev.to/x/1"})
    assert calls == [], "mirroring was switched off in the module settings"


# ── campaigns ───────────────────────────────────────────────────────────────

def test_a_testing_wave_is_a_campaign_kind(store):
    created = service.create_campaign({"project_id": "schema", "name": "Schema testers",
                                       "kind": "testing"}, store)
    campaign = created["campaign"]
    assert campaign["kind"] == "testing"
    assert service.create_campaign({"project_id": "schema", "name": "Plain"}, store)["campaign"]["kind"] == "general"

    with pytest.raises(ValueError, match="unknown campaign kind"):
        service.create_campaign({"project_id": "schema", "name": "Bad", "kind": "spam"}, store)
    with pytest.raises(ValueError, match="unknown campaign kind"):
        service.update_campaign(campaign["id"], {"kind": "viral"}, store=store)

    promoted = service.update_campaign(campaign["id"], {"kind": "reply"}, store=store)
    assert promoted["campaign"]["kind"] == "reply"


def test_a_v3_campaign_table_gains_its_kind(tmp_path):
    """An existing database keeps its campaigns; they become kind='general'."""
    import sqlite3

    import navig_distribution.store as store_mod

    db = tmp_path / "data" / "distribution" / "distribution.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY);
        INSERT INTO schema_version (version) VALUES (3);
        CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
                               slug TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
                               created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '');
        CREATE TABLE campaigns (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL,
            objective TEXT NOT NULL DEFAULT '', audience TEXT NOT NULL DEFAULT '',
            regions TEXT NOT NULL DEFAULT '[]', languages TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'proposed', thesis TEXT,
            success_criteria TEXT NOT NULL DEFAULT '[]', budget_cents INTEGER NOT NULL DEFAULT 0,
            starts_at TEXT, ends_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO projects (id, name, created_at, updated_at) VALUES ('schema', 'Schema', 'x', 'x');
        INSERT INTO campaigns (id, project_id, name, created_at, updated_at)
            VALUES ('cmp-old', 'schema', 'Old wave', 'x', 'x');
    """)
    conn.commit()
    conn.close()

    fresh = store_mod.DistributionStore(db)
    assert fresh.get_schema_version() == store_mod.DistributionStore.SCHEMA_VERSION
    assert fresh.get_campaign("cmp-old")["kind"] == "general"


def test_a_campaign_can_be_edited_and_refuses_unknown_fields(store):
    created = service.create_campaign({"project_id": "schema", "name": "Edit me"}, store)
    cid = created["campaign"]["id"]
    updated = service.update_campaign(cid, {"status": "active", "objective": "Measured reach",
                                            "channel_ids": ["devto-community"]}, store=store)
    assert updated["campaign"]["status"] == "active"
    assert updated["campaign"]["objective"] == "Measured reach"
    assert [c["channel_id"] for c in updated["channels"]] == ["devto-community"]
    with pytest.raises(ValueError, match="cannot be edited"):
        service.update_campaign(cid, {"id": "hijack"}, store=store)
    with pytest.raises(ValueError, match="status must be one of"):
        service.update_campaign(cid, {"status": "viral"}, store=store)
    with pytest.raises(KeyError, match="not found in project navig"):
        service.update_campaign(cid, {"name": "x"}, store=store, project_id="navig")


def test_deleting_a_used_campaign_archives_it_instead(store):
    used = service.create_campaign({"project_id": "schema", "name": "Has history"}, store)["campaign"]
    service.create_content({"project_id": "schema", "campaign_id": used["id"],
                            "title": "Attached", "blocks": [{"kind": "headline", "text": "Attached"}]},
                           store)
    result = service.delete_campaign(used["id"], store=store)
    assert result["deleted"] is False and result["archived"] is True
    assert store.get_campaign(used["id"])["status"] == "archived"

    unused = service.create_campaign({"project_id": "schema", "name": "Empty"}, store)["campaign"]
    gone = service.delete_campaign(unused["id"], store=store)
    assert gone["deleted"] is True
    assert store.get_campaign(unused["id"]) is None


# ── scheduled publications ──────────────────────────────────────────────────

def _scheduled(store, when: datetime):
    _approval_channel(store)
    pub = service.prepare_publication({
        "project_id": "schema", "channel_id": "devto-community",
        "content_id": _content(store)["id"], "identity_id": "world-schema",
        "scheduled_for": when.isoformat()}, store)["publication"]
    return service.approve_publication(pub["id"], by="tests", store=store)["publication"]


def test_an_approved_future_publication_waits_in_scheduled(store, monkeypatch):
    monkeypatch.setattr("navig_distribution.social_bridge.mirror_receipt", lambda *a: None)
    when = datetime.now(timezone.utc) + timedelta(hours=2)
    pub = _scheduled(store, when)
    assert pub["status"] == "SCHEDULED"
    calls: list = []

    early = service.publish(pub["id"], store=store,
                            social_publish=lambda **kw: calls.append(kw) or {"ok": True, "url": "https://x"})
    assert early["ok"] is False and early.get("scheduled") is True
    assert calls == [], "a scheduled row is never submitted before its approved time"

    nothing = service.publish_due(store=store, social_publish=lambda **kw: {"ok": True})
    assert nothing["due"] == 0

    later = when + timedelta(minutes=1)
    dry = service.publish_due(store=store, now=later, dry_run=True)
    assert dry["due"] == 1 and dry["results"][0]["would_publish"] is True
    assert calls == []

    ran = service.publish_due(store=store, now=later,
                              social_publish=lambda **kw: {"ok": True, "url": "https://dev.to/x/2"})
    assert ran["results"][0]["ok"] is True
    assert store.get_publication(pub["id"])["status"] == "PUBLISHED"


def test_revoking_a_scheduled_publication_steps_it_back(store):
    pub = _scheduled(store, datetime.now(timezone.utc) + timedelta(days=1))
    revoked = service.revoke_publication(pub["id"], by="tests", store=store)
    assert revoked["publication"]["status"] == "NEEDS_APPROVAL"


def test_rescheduling_without_reapproval_is_blocked(store):
    pub = _scheduled(store, datetime.now(timezone.utc) + timedelta(hours=1))
    moved = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    store.save_publication({**store.get_publication(pub["id"]), "scheduled_for": moved})
    result = service.publish(pub["id"], store=store, social_publish=lambda **kw: {"ok": True})
    assert result["ok"] is False
    assert any("different publication time" in b["detail"] for b in result["gate"]["blockers"])


def test_a_bad_schedule_is_refused(store):
    with pytest.raises(ValueError, match="ISO date-time"):
        service.prepare_publication({"project_id": "schema", "channel_id": "devto-community",
                                     "content_id": _content(store)["id"],
                                     "identity_id": "world-schema", "scheduled_for": "tomorrow"},
                                    store)


# ── provenance ──────────────────────────────────────────────────────────────

def test_a_new_verification_appends_provenance(store):
    record = json.loads((seed.DATA / "channels.json").read_text(encoding="utf-8"))[0]
    research.import_records(store, [{**record, "verifiedAt": "2026-09-01"}],
                            source="tests", project_ids=["schema"], apply=True)
    research.import_records(store, [{**record, "verifiedAt": "2026-10-20"}],
                            source="tests", project_ids=["schema"], apply=True)
    research.import_records(store, [{**record, "verifiedAt": "2026-10-20"}],
                            source="tests", project_ids=["schema"], apply=True)
    readings = [s["fetched_at"] for s in store.list_sources(record["id"])]
    assert "2026-09-01" in readings and "2026-10-20" in readings, "history kept"
    assert readings.count("2026-10-20") == 1, "the same reading is idempotent"
    assert readings[0] == "2026-10-20", "newest first"


# ── the CDP form operator ───────────────────────────────────────────────────

def test_the_destination_lock_is_exclusive_and_expires(tmp_path):
    with cdp_operator.destination_lock("newrpg", directory=tmp_path):
        with pytest.raises(cdp_operator.OperatorError, match="in progress"):
            with cdp_operator.destination_lock("newrpg", directory=tmp_path):
                pass
    # released: the next run gets it
    with cdp_operator.destination_lock("newrpg", directory=tmp_path):
        pass
    # a dead run's lock expires
    stale = tmp_path / "form-newrpg.lock"
    stale.write_text("{}", encoding="utf-8")
    with cdp_operator.destination_lock("newrpg", directory=tmp_path, ttl=-1):
        pass


def test_a_personal_profile_is_refused(monkeypatch):
    from navig_browser import profiles

    monkeypatch.setattr(profiles, "get_profile",
                        lambda name: profiles.Profile(name=name, port=9280, user_data_dir="x", real=True))
    with pytest.raises(cdp_operator.OperatorError, match="personal browser profile"):
        cdp_operator.resolve_profile_port("me")
    monkeypatch.setattr(profiles, "get_profile", lambda name: None)
    with pytest.raises(cdp_operator.OperatorError, match="no browser profile"):
        cdp_operator.resolve_profile_port("ghost")


class _FakeCdp:
    def __init__(self, tmp_path, *, via="cdp", present=True):
        self.via, self.present, self.tmp_path = via, present, tmp_path
        self.scripts: list[str] = []

    async def eval_js(self, port, expression):
        self.scripts.append(expression)
        if "location.href" in expression:
            return {"ok": True, "result": "https://fixture.test/form"}
        if "document.title" in expression:
            return {"ok": True, "result": "Submit"}
        if "querySelector" in expression:
            return {"ok": True, "result": "ok" if self.present else "missing"}
        return {"ok": True, "result": "Form body"}

    async def screenshot(self, port, out=None):
        path = self.tmp_path / "desktop.png"
        path.write_bytes(b"png")
        return {"ok": True, "via": self.via, "path": str(path)}


def test_the_operator_fills_through_the_page_and_reports_stale_maps(tmp_path, monkeypatch):
    fake = _FakeCdp(tmp_path)
    monkeypatch.setattr(cdp_operator, "_cdp", lambda: fake)
    op = cdp_operator.CdpFormOperator(9280, evidence_dir=tmp_path)
    asyncio.run(op.fill("input[name=title]", 'A "quoted" title'))
    assert '\\"quoted\\"' in fake.scripts[-1], "values are JSON-escaped into the page"
    assert asyncio.run(op.preview()).startswith("Submit")

    fake.present = False
    with pytest.raises(cdp_operator.OperatorError, match="map is stale"):
        asyncio.run(op.fill("input[name=gone]", "x"))


def test_a_desktop_screenshot_is_never_kept_as_evidence(tmp_path, monkeypatch):
    fake = _FakeCdp(tmp_path, via="os-automation")
    monkeypatch.setattr(cdp_operator, "_cdp", lambda: fake)
    op = cdp_operator.CdpFormOperator(9280, evidence_dir=tmp_path)
    with pytest.raises(cdp_operator.OperatorError, match="no CDP page"):
        asyncio.run(op.preview())
    assert not (tmp_path / "desktop.png").exists(), "the OS capture is deleted, not stored"


def test_a_busy_destination_leaves_the_row_untouched(store, tmp_path, monkeypatch):
    from navig_distribution import form_adapter

    _approval_channel(store, "newrpg")
    monkeypatch.setattr(form_adapter, "available", lambda channel: True)
    monkeypatch.setattr(cdp_operator, "_lock_dir", lambda: tmp_path)
    pub = service.prepare_publication({
        "project_id": "schema", "channel_id": "newrpg",
        "content_id": _content(store, channel_id="newrpg")["id"],
        "identity_id": "world-schema"}, store)["publication"]
    if pub["status"] == "NEEDS_APPROVAL":
        pub = service.approve_publication(pub["id"], by="tests", store=store)["publication"]
    before = store.get_publication(pub["id"])["status"]
    with cdp_operator.destination_lock("newrpg", directory=tmp_path):
        result = service.publish(pub["id"], store=store, form_operator=object())
    assert result.get("busy") is True
    assert store.get_publication(pub["id"])["status"] == before
