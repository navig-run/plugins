"""The store and the SCHEMA migration — no data lost, nothing re-minted."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig_distribution import seed
from navig_distribution.store import DistributionStore

DATA = Path(__file__).resolve().parents[1] / "navig_distribution" / "data" / "seed"


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    return DistributionStore(tmp_path / "distribution.db")


def test_schema_version_is_the_store_constant(store):
    assert store.get_schema_version() == DistributionStore.SCHEMA_VERSION


def test_import_preserves_every_channel_id_and_verdict(store):
    result = seed.import_all(store)
    raw = json.loads((DATA / "channels.json").read_text(encoding="utf-8"))
    imported = {c["id"]: c for c in store.list_channels(limit=1000)}

    assert result["applied"] is True
    assert len(imported) == len(raw) == 145
    assert {r["id"] for r in raw} == set(imported)

    ineligible = [r for r in raw if r["status"] == "INELIGIBLE"]
    assert ineligible, "the dataset must contain ineligible channels"
    for record in ineligible:
        assert imported[record["id"]]["disqualifier"] == record["disqualifier"]


def test_import_keeps_verification_evidence(store):
    seed.import_all(store)
    channel = store.get_channel("newrpg")
    assert channel is not None
    assert channel["verify_source_url"] == "https://newrpg.com/add-game/"
    assert channel["confidence"] == "high"
    sources = store.list_sources("newrpg")
    assert [s["url"] for s in sources] == ["https://newrpg.com/add-game/"]


def test_import_is_idempotent(store):
    first = seed.import_all(store)
    second = seed.import_all(store)
    assert first["applied"] is True
    assert second["applied"] is False
    assert store.count_channels() == 145


def test_campaigns_and_phases_survive_with_the_real_join(store):
    seed.import_all(store)
    campaigns = store.list_campaigns("schema")
    assert len(campaigns) == 10

    claim_your_city = next(c for c in campaigns if c["id"] == "claim-your-city")
    linked = store.list_campaign_channels(claim_your_city["id"])
    assert linked, "a campaign whose phase is used by channels must have linked channels"
    phases = store._read_all("SELECT id FROM phases")
    assert len(phases) == 12


def test_imported_drafts_and_journal_are_marked_as_imported(store):
    seed.import_all(store)
    contents = store.list_contents("schema")
    imported = [c for c in contents if c["legacy_id"]]
    assert len(imported) == 2

    full = store.get_content(imported[0]["id"])
    assert full["meta"]["imported"] is True
    assert full["legacy_hash"], "the SCHEMA content hash must be preserved"
    assert any(block["kind"] == "headline" for block in full["blocks"])

    publications = store.list_publications("schema")
    assert len(publications) == 4
    assert {p["legacy_id"].startswith("att_") for p in publications} == {True}
    assert {p["status"] for p in publications} == {"BLOCKED"}
    attempts = store.list_attempts(publications[0]["id"])
    assert attempts and attempts[0]["step"] == "import"


def test_journal_rows_keep_their_receipt_evidence(store):
    seed.import_all(store)
    pub = next(p for p in store.list_publications("schema") if p["channel_id"] == "newrpg")
    assert pub["receipt"]["evidence_ref"] == "manual-newrpg.md"
    assert pub["receipt"]["outcome"] == "blocked"
    assert pub["url"] is None


def test_seed_run_records_a_digest_and_counts(store):
    seed.import_all(store)
    runs = store.list_seeds()
    assert len(runs) == 1
    assert runs[0]["digest"]
    assert runs[0]["counts"]["channels"] == 145
    assert "SCHEMA" in runs[0]["source"]


