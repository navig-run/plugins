"""Discovery is a pipeline with a contract, not a bulk paste.

These tests pin the three things that make an increment trustworthy: the
validator rejects the records that would poison the database, dedupe reports
every merge it performs, and an import is idempotent and provenance-stamped.
"""

from __future__ import annotations

import json

import pytest

from navig_distribution import research, seed
from navig_distribution.store import DistributionStore


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


BASE = {
    "id": "example-new-directory",
    "platform": "web-directory",
    "name": "Example New Directory",
    "url": "https://example.test/",
    "submitUrl": "https://example.test/submit",
    "language": "en",
    "country": "global",
    "audience": ["indie devs"],
    "category": "startup-directory",
    "fit": "A directory whose audience overlaps the project's.",
    "trafficNote": None,
    "activityNote": "Front page shows new entries dated today (2026-10-19)",
    "submissionType": "self-serve-form",
    "accountRequired": True,
    "eligibility": ["An account is required"],
    "selfPromoPolicy": "not stated",
    "aiPolicy": "unknown",
    "automationPolicy": "unknown",
    "mediaRequirements": "Icon and screenshots",
    "cost": "free",
    "contractual": None,
    "moderation": "Manual review",
    "risk": "low",
    "riskReasons": ["No stated policy on automation"],
    "narrativeAngle": "C",
    "contentFormat": "Listing: name, url, description, tags",
    "campaign": "inventory",
    "verifySourceUrl": "https://example.test/submit",
    "verifiedAt": "2026-10-19",
    "confidence": "high",
    "status": "VERIFIED",
    "disqualifier": None,
    "notes": "Verify before use.",
}


def test_the_contract_accepts_a_complete_record():
    assert research.validate(BASE) == []


def test_a_missing_field_is_named():
    broken = {k: v for k, v in BASE.items() if k != "riskReasons"}
    errors = research.validate(broken)
    assert errors and "riskReasons" in errors[0]


def test_verified_cannot_be_low_confidence():
    errors = research.validate({**BASE, "confidence": "low"})
    assert any("VERIFIED" in error and "confidence" in error for error in errors)


def test_ineligible_must_name_its_disqualifier():
    errors = research.validate({**BASE, "status": "INELIGIBLE", "disqualifier": None})
    assert any("disqualifier" in error for error in errors)


def test_automation_allowed_requires_verified():
    errors = research.validate({**BASE, "status": "RESEARCHING", "automationPolicy": "allowed"})
    assert any("evidence first" in error for error in errors)


def test_a_relative_url_is_rejected_instead_of_guessed():
    errors = research.validate({**BASE, "url": "example.test"})
    assert any("url" in error for error in errors)


def test_dedupe_keeps_the_better_verified_record_and_reports_the_merge():
    weaker = {**BASE, "id": "example-duplicate", "confidence": "medium",
              "verifiedAt": "2026-09-01", "url": "https://www.example.test/?utm_source=x"}
    kept, merges = research.dedupe([weaker, BASE])
    assert len(kept) == 1
    assert kept[0]["id"] == BASE["id"]
    assert merges and merges[0]["dropped"] == "example-duplicate"


def test_import_refuses_the_whole_batch_when_one_record_is_invalid(store):
    before = store.count_channels()
    result = research.import_records(store, [BASE, {**BASE, "id": "Bad Id"}],
                                     source="tests", apply=True)
    assert result["applied"] is False
    assert result["imported"] == 0
    assert store.count_channels() == before


def test_import_writes_the_channel_its_evidence_and_its_eligibility(store):
    result = research.import_records(store, [BASE], source="tests", project_ids=["schema"],
                                     apply=True)
    assert result["applied"] is True
    assert result["imported"] == 1

    channel = store.get_channel(BASE["id"])
    assert channel["name"] == BASE["name"]
    assert channel["automation_policy"] == "unknown"
    assert store.list_sources(BASE["id"])[0]["url"] == BASE["verifySourceUrl"]

    row = store.get_project_channel("schema", BASE["id"])
    assert row["eligibility"] in {"eligible", "conditional"}
    assert row["mode"] == "manual"  # unknown automation can only ever be manual
    assert row["verified_by"] == "research:tests"

    runs = [run for run in store.list_seeds() if run["source"] == "tests"]
    assert runs and runs[0]["counts"]["imported"] == 1


def test_import_is_idempotent_at_the_row_level(store):
    research.import_records(store, [BASE], source="tests", project_ids=["schema"], apply=True)
    research.import_records(store, [BASE], source="tests", project_ids=["schema"], apply=True)
    assert store.count_channels() == 146


def test_dry_run_writes_nothing(store):
    before = store.count_channels()
    result = research.import_records(store, [BASE], source="tests", apply=False)
    assert result["dry_run"] is True
    assert result["would_import"] == 1
    assert store.count_channels() == before


def test_staleness_lists_old_and_unverified_channels(store):
    store.save_channel({**store.get_channel("newrpg"), "verified_at": "2024-01-01"})
    store.save_channel({**store.get_channel("crazygames"), "verified_at": None})
    rows = research.stale(store, days=120)
    ids = {row["id"] for row in rows}
    assert {"newrpg", "crazygames"} <= ids


def test_a_vendor_json_file_loads_and_validates(tmp_path):
    path = tmp_path / "batch.json"
    path.write_text(json.dumps([BASE]), encoding="utf-8")
    records = research.load(path)
    assert len(records) == 1
    assert research.validate(records[0]) == []
