"""Attribution: copy what Social measured, never invent the rest."""

from __future__ import annotations

import pytest

from navig_distribution import analytics, seed, service
from navig_distribution.store import DistributionStore


@pytest.fixture()
def store(tmp_path) -> DistributionStore:
    s = DistributionStore(tmp_path / "distribution.db")
    seed.import_all(s)
    return s


def test_absence_of_social_is_a_state_not_a_crash(store, monkeypatch):
    monkeypatch.setattr(analytics, "_scorecard", lambda: None)
    result = analytics.sync_from_social(store, "schema")
    assert result["ok"] is False
    assert result["available"] is False
    assert result["events"] == 0
    assert analytics.availability()["available"] is False


def test_measured_metrics_are_copied_and_unmeasured_ones_are_not(store, monkeypatch):
    card = {
        "campaign": "claim-your-city",
        "networks": [
            {"network": "reddit", "clicks": 12, "views": 300, "likes": None, "link": "https://schema.cx/?ref=reddit"},
            {"network": "telegram", "clicks": 0, "views": 40},
        ],
    }
    monkeypatch.setattr(analytics, "_scorecard", lambda: (lambda campaign: card))
    store.set_campaign_channels("claim-your-city", ["reddit-pbbg"])
    monkeypatch.setattr(analytics, "_scorecard",
                        lambda: (lambda campaign: card if campaign == "claim-your-city" else {"networks": []}))

    result = analytics.sync_from_social(store, "schema")
    assert result["ok"] is True
    assert result["campaigns"] >= 1
    assert result["events"] > 0

    summary = store.analytics_summary("schema")
    assert summary["clicks"]["total"] == 12  # the zero-click network contributed nothing
    assert summary["views"]["total"] == 340
    assert "likes" not in summary  # never measured, so never written

    events = [e for e in store._read_all("SELECT channel_id, utm FROM analytics_events")]
    assert any(row[0] == "reddit-pbbg" for row in events)


def test_dry_run_writes_nothing(store, monkeypatch):
    card = {"networks": [{"network": "reddit", "clicks": 5}]}
    monkeypatch.setattr(analytics, "_scorecard", lambda: (lambda campaign: card))
    result = analytics.sync_from_social(store, "schema", apply=False)
    assert result["events"] > 0
    assert store.analytics_summary("schema") == {}


def test_a_visit_needs_its_ref(store):
    with pytest.raises(ValueError):
        analytics.record_visit(store, project_id="schema", ref="")
    event = analytics.record_visit(store, project_id="schema", ref="reddit-pbbg",
                                   url="https://schema.cx/")
    assert event["kind"] == "visit"
    assert store.analytics_summary("schema")["visit"]["count"] == 1


def test_the_funnel_reports_measured_and_unmeasured_steps(store):
    analytics.record_visit(store, project_id="schema", ref="newrpg")
    data = analytics.funnel(store, "schema")
    steps = {step["step"]: step for step in data["steps"]}
    assert steps["visit"]["measured"] is True
    assert steps["visit"]["value"] == 1
    assert steps["passport"]["measured"] is False
    assert steps["passport"]["value"] is None


def test_the_service_analytics_still_separates_outcomes_from_gaps(store):
    analytics.record_visit(store, project_id="schema", ref="newrpg")
    data = service.analytics("schema", store)
    visits = next(step for step in data["funnel"] if step["step"] == "visit")
    assert visits["measured"] is True
    assert "conversions" in data["not_measured"]

