"""Approval lifecycle — expiry, revocation and the v1 → v2 migration.

The gate has always *read* ``expires_at`` and ``revoked_at``; until this pass
nothing wrote them and the columns did not exist, so both branches were dead.
"""

from __future__ import annotations

import sqlite3

from navig_distribution import seed, service
from navig_distribution.store import DistributionStore


def _store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


def _prepare_approval_mode(store):
    """An approval-mode publication on a provider-mapped channel."""
    channel = {**store.get_channel("devto-community"), "automation_policy": "allowed",
               "risk": "low", "verified_at": "2026-10-18"}
    store.save_channel(channel)
    service.recompute_project("schema", store)
    content = service.create_content({
        "project_id": "schema", "channel_id": "devto-community",
        "title": "Approval lifecycle for a real publication",
        "blocks": [
            {"kind": "headline", "text": "Approval lifecycle for a real publication"},
            {"kind": "paragraph", "text": (
                "This document exists to prove that approvals expire, that revoking "
                "one stops the gate, and that a v1 database migrates to the schema "
                "the gate actually reads. Concrete nouns, honest length, no filler.")},
            {"kind": "cta", "text": "https://schema.cx/?ref=approval-test"},
        ],
        "meta": {"canonical_url": "https://schema.cx/?ref=approval-test"},
    }, store)
    prepared = service.prepare_publication({
        "project_id": "schema", "channel_id": "devto-community",
        "content_id": content["id"], "identity_id": "world-schema",
    }, store)
    assert prepared["publication"]["status"] == "NEEDS_APPROVAL"
    return service.approve_publication(
        prepared["publication"]["id"], by="tests", store=store)


def test_approve_writes_an_expiry_the_gate_can_actually_check(tmp_path):
    store = _store(tmp_path)
    approved = _prepare_approval_mode(store)
    approval = approved["approval"]
    assert approval["expires_at"], "approve() must write the expiry the gate reads"
    assert approval["expires_at"] > approval["approved_at"], "expiry must be in the future"
    assert approval.get("revoked_at") is None

    # Make it stale, and the gate refuses with its previously-dead branch.
    store.save_approval({**approval, "expires_at": "2020-01-01T00:00:00Z"})
    result = service.publish(approved["publication"]["id"], store=store,
                             social_publish=lambda **kw: {"ok": True, "url": "https://x"})
    assert result["ok"] is False
    blockers = [b["detail"] for b in result["gate"]["blockers"]]
    assert any("expired" in d for d in blockers), blockers


def test_revoking_an_approval_stops_the_gate_and_steps_the_row_back(tmp_path):
    store = _store(tmp_path)
    approved = _prepare_approval_mode(store)
    pub_id = approved["publication"]["id"]

    revoked = service.revoke_publication(pub_id, by="tests", reason="changed our mind",
                                         store=store)
    assert revoked["approval"]["status"] == "revoked"
    assert revoked["approval"]["revoked_at"]
    assert revoked["publication"]["status"] == "NEEDS_APPROVAL"

    result = service.publish(pub_id, store=store,
                             social_publish=lambda **kw: {"ok": True, "url": "https://x"})
    assert result["ok"] is False
    blockers = [b["detail"] for b in result["gate"]["blockers"]]
    assert any("not live" in d for d in blockers), blockers


def test_a_v1_database_migrates_to_the_current_schema(tmp_path):
    path = tmp_path / "distribution.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO schema_version (version) VALUES (1)")
    conn.execute("""
        CREATE TABLE approvals (
            id            TEXT PRIMARY KEY,
            publication_id TEXT NOT NULL,
            project_id    TEXT NOT NULL,
            channel_id    TEXT NOT NULL,
            identity_id   TEXT NOT NULL,
            content_hash  TEXT NOT NULL,
            assets_hash   TEXT NOT NULL DEFAULT '',
            final_url     TEXT,
            scheduled_for TEXT,
            status        TEXT NOT NULL DEFAULT 'approved',
            approved_by   TEXT NOT NULL DEFAULT 'operator',
            approved_at   TEXT NOT NULL,
            note          TEXT
        )
    """)
    conn.commit()
    conn.close()

    DistributionStore(path)  # construction runs the v1 → v2 migration
    conn = sqlite3.connect(path)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(approvals)")}
    version = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()[0]
    conn.close()
    assert {"revoked_at", "expires_at"} <= columns
    assert version == DistributionStore.SCHEMA_VERSION, (
        "migration tests assert against SCHEMA_VERSION, never a literal"
    )
