"""Eligibility is per project, and the mode can never be raised by a profile."""

from __future__ import annotations

import pytest

from navig_distribution import eligibility, policy, seed, service
from navig_distribution.store import DistributionStore


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


def test_the_same_channel_scores_differently_per_project(store):
    channel = store.get_channel("newrpg")  # a browser-game directory
    schema = store.get_project("schema")
    navig = store.get_project("navig")

    schema_row = eligibility.evaluate(schema, channel)
    navig_row = eligibility.evaluate(navig, channel)

    assert schema_row["fit_score"] > navig_row["fit_score"]
    assert navig_row["eligibility"] == "ineligible"
    assert "browser-game-directory" in " ".join(schema_row["reasons"])
    assert schema_row["mode"] == policy.MANUAL  # the site never stated automation is fine


def test_a_project_can_forbid_a_channel_category(store):
    project = store.get_project("navig")
    channel = store.get_channel("newrpg")
    row = eligibility.evaluate(project, channel)
    assert row["eligibility"] == "ineligible"
    assert any("forbids" in reason for reason in row["exclusions"])


def test_no_destination_is_automatic_without_an_allowlist(store):
    """110 of the imported channels have automationPolicy 'unknown'; none may be AUTO."""
    pub_policy = store.get_setting("publication_policy")
    assert pub_policy["autoAllowlist"] == []
    modes = {pc["mode"] for p in store.list_projects() for pc in store.list_project_channels(p["id"])}
    assert "auto" not in modes


def test_unknown_automation_resolves_to_manual():
    channel = {"id": "x", "automation_policy": "unknown", "risk": "low",
               "submission_type": "self-serve-form", "cost": "free"}
    mode, reasons = policy.resolve_mode(channel, policy=policy.default_policy())
    assert mode == policy.MANUAL
    assert any("not stated" in r or "not stated that automation" in r for r in reasons)


def test_automation_allowed_but_risky_stays_manual():
    channel = {"id": "x", "automation_policy": "allowed", "risk": "high",
               "submission_type": "self-serve-form", "cost": "free"}
    mode, _ = policy.resolve_mode(channel, policy=policy.default_policy())
    assert mode == policy.MANUAL


def test_automation_allowed_low_risk_needs_approval_not_auto():
    channel = {"id": "x", "automation_policy": "allowed", "risk": "low",
               "submission_type": "self-serve-form", "cost": "free"}
    mode, _ = policy.resolve_mode(channel, policy=policy.default_policy())
    assert mode == policy.APPROVAL


def test_allowlist_is_required_for_auto_and_still_needs_a_low_risk_destination():
    channel = {"id": "x", "automation_policy": "allowed", "risk": "low",
               "submission_type": "self-serve-form", "cost": "free"}
    pub_policy = {**policy.default_policy(), "autoAllowlist": ["x"]}
    mode, _ = policy.resolve_mode(channel, policy=pub_policy)
    assert mode == policy.AUTO

    risky = {**channel, "risk": "medium"}
    mode, _ = policy.resolve_mode(risky, policy=pub_policy)
    assert mode == policy.MANUAL


def test_manual_channel_list_wins_over_the_site_permitting_automation():
    channel = {"id": "hacker-news-show-hn", "automation_policy": "allowed", "risk": "low",
               "submission_type": "self-serve-form", "cost": "free"}
    pub_policy = {**policy.default_policy(), "autoAllowlist": ["hacker-news-show-hn"],
                  "manualChannels": ["hacker-news-show-hn"]}
    mode, reasons = policy.resolve_mode(channel, policy=pub_policy)
    assert mode == policy.MANUAL
    assert "manual-only list" in " ".join(reasons)


def test_operator_override_can_lower_but_never_raise_the_mode(store):
    channel = store.get_channel("newrpg")
    with pytest.raises(PermissionError):
        service.set_channel_mode("schema", channel["id"], mode=policy.AUTO, store=store)

    lowered = service.set_channel_mode("schema", channel["id"], mode=policy.MANUAL, store=store)
    assert lowered["mode"] == policy.MANUAL


def test_plan_ranks_and_explains(store):
    result = service.plan("schema", limit=10, store=store)
    assert result["count"] == 10
    scores = [row["fit_score"] for row in result["rows"]]
    assert scores == sorted(scores, reverse=True)
    assert all(row["reasons"] for row in result["rows"])
    assert all(row["mode"] in policy.MODES for row in result["rows"])


def test_eligibility_is_scoped_to_its_project(store):
    """A row written for SCHEMA must never appear in NAVIG's list."""
    schema_rows = {r["channel_id"] for r in store.list_project_channels("schema")}
    navig_rows = {r["channel_id"] for r in store.list_project_channels("navig")}
    assert schema_rows == navig_rows  # both cover the catalog...
    assert store.get_project_channel("navig", "newrpg")["eligibility"] == "ineligible"
    assert store.get_project_channel("schema", "newrpg")["eligibility"] != "ineligible"


def test_needs_classification_projects_score_nothing(store):
    project = store.get_project("getbossed")
    assert project["status"] == "needs-classification"
    rows = store.list_project_channels("getbossed")
    assert all(row["fit_score"] == 0 for row in rows)
    assert service.project_readiness(project)["ready"] is False
