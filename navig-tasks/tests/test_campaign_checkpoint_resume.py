"""Checkpoint contract, the no-checkpoint blocker, resume/re-arm and the adapter."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from navig_tasks import campaign as CP
from navig_tasks import engine

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


def _campaign(store, tmp_path, **overrides):
    params = {
        "project": "NAVIG",
        "title": "Ship v1",
        "phases": "build,ship",
        "workspace": tmp_path / "ws",
        "start": True,
        "now": NOW,
    }
    params.update(overrides)
    return CP.create_campaign(store, **params)


def test_checkpoint_writes_the_shared_json_and_markdown(store, tmp_path):
    row = _campaign(store, tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "proof.txt").write_text("tests: 1 pass\n", encoding="utf-8")
    result = CP.record_checkpoint(
        store,
        row["id"],
        status="in_progress",
        done=["wrote proof.txt"],
        next=["finish round two"],
        evidence=["proof.txt"],
        risks=["tight deadline"],
        now=NOW,
    )
    payload = result["checkpoint"]
    assert payload == {
        "round": 1,
        "status": "in_progress",
        "done": ["wrote proof.txt"],
        "next": ["finish round two"],
        "evidence": ["proof.txt"],
        "risks": ["tight deadline"],
        "phase": "build",
    }
    json_path = workspace / ".navig/campaigns" / row["id"] / "checkpoint-1.json"
    md_path = workspace / ".navig/campaigns" / row["id"] / "checkpoint.md"
    assert json_path.exists() and md_path.exists()
    assert "finish round two" in md_path.read_text(encoding="utf-8")
    fresh = store.get_campaign(row["id"])
    assert fresh["checkpoint"] == payload
    assert fresh["round"] == 1
    receipt = CP.receipts(store, row["id"])[-1]
    assert receipt["kind"] == "checkpoint"
    assert receipt["round"] == 1
    assert receipt["metadata"]["campaign_id"] == row["id"]


def test_checkpoint_without_evidence_cites_its_own_file(store, tmp_path):
    row = _campaign(store, tmp_path)
    result = CP.record_checkpoint(store, row["id"], status="done", next=[], now=NOW)
    evidence = result["checkpoint"]["evidence"]
    assert evidence == [f".navig/campaigns/{row['id']}/checkpoint-1.json"]
    assert CP.validate_checkpoint(result["checkpoint"], tmp_path / "ws")[0] is True


def test_checkpoint_refuses_evidence_outside_the_workspace(store, tmp_path):
    row = _campaign(store, tmp_path)
    with pytest.raises(CP.CampaignError) as refused:
        CP.record_checkpoint(
            store, row["id"], evidence=["does-not-exist.txt"], now=NOW
        )
    assert "evidence" in str(refused.value).lower()
    assert store.get_campaign(row["id"])["checkpoint"] == {}
    assert not (
        tmp_path / "ws" / ".navig/campaigns" / row["id"] / "checkpoint-1.json"
    ).exists()


def test_path_escape_evidence_is_refused(store, tmp_path):
    row = _campaign(store, tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    with pytest.raises(CP.CampaignError):
        CP.record_checkpoint(store, row["id"], evidence=["../outside.txt"], now=NOW)


def test_resume_from_checkpoint_rearms_due_tasks(store, tmp_path):
    row = _campaign(store, tmp_path)
    snoozed = engine.add_task(
        store, project="NAVIG", title="Snoozed", due="2026-10-20 09:00",
        campaign=row["id"], now=NOW - timedelta(days=2),
    )
    engine.snooze_task(store, snoozed["id"], duration="2h", now=NOW - timedelta(days=2))
    due = engine.add_task(
        store, project="NAVIG", title="Due", due="2026-10-21 09:00",
        campaign=row["id"], now=NOW,
    )
    CP.record_checkpoint(
        store, row["id"], status="in_progress", next=["keep going"], now=NOW
    )
    CP.pause_campaign(store, row["id"], now=NOW)

    resumed = CP.resume_campaign(store, row["id"], now=NOW)
    assert resumed["campaign"]["state"] == "active"
    assert resumed["checkpoint"]["round"] == 1
    assert store.get_task(snoozed["id"])["status"] == "open"
    assert due["id"] in {task["id"] for task in resumed["rearmed"]}
    assert snoozed["id"] in {task["id"] for task in resumed["rearmed"]}
    kinds = [event["kind"] for event in store.list_events(campaign_id=row["id"])]
    assert "campaign.task_rearmed" in kinds
    assert "campaign.task_due" in kinds
    receipt = CP.receipts(store, row["id"])[-1]
    assert receipt["kind"] == "resume"
    assert receipt["metadata"]["rearmed"] == 2


def test_resume_keeps_a_future_snooze_asleep(store, tmp_path):
    row = _campaign(store, tmp_path)
    task = engine.add_task(store, project="NAVIG", title="Later", campaign=row["id"], now=NOW)
    engine.snooze_task(store, task["id"], duration="2d", now=NOW)
    resumed = CP.resume_campaign(store, row["id"], now=NOW)
    assert store.get_task(task["id"])["status"] == "snoozed"
    assert resumed["rearmed"] == []


def test_a_checkpoint_blocked_campaign_needs_force_to_resume(store, tmp_path):
    row = _campaign(store, tmp_path)
    CP.record_checkpoint(
        store, row["id"], status="blocked", next=["need key"], risks=["no key"], now=NOW
    )
    with pytest.raises(CP.CampaignError) as blocked:
        CP.resume_campaign(store, row["id"], now=NOW)
    assert "blocked" in str(blocked.value).lower()
    resumed = CP.resume_campaign(store, row["id"], force=True, now=NOW)
    assert resumed["campaign"]["state"] == "active"
    assert resumed["campaign"]["terminal"] is None


def test_a_budget_blocked_campaign_cannot_resume_while_spent(store, tmp_path):
    row = _campaign(store, tmp_path, tokens=10)
    store.update_campaign(
        row["id"], {"used": {"tokens": 10, "failures": 0}, "state": "blocked", "terminal": "budget", "blocker": "budget-token"}
    )
    with pytest.raises(CP.CampaignError) as spent:
        CP.resume_campaign(store, row["id"], force=True, now=NOW)
    assert "budget" in str(spent.value).lower()


def test_checkpoint_alias_matches_the_goal_contract_name(store, tmp_path):
    row = _campaign(store, tmp_path)
    assert CP.record_goal_checkpoint is CP.record_checkpoint
    result = CP.record_goal_checkpoint(store, row["id"], status="done", next=[], now=NOW)
    assert result["checkpoint"]["round"] == 1
