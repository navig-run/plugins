"""Campaign model: rows, attachment, phase progress and advance/completion gates."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from navig_tasks import campaign as CP
from navig_tasks import engine

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


def _campaign(store, tmp_path, **overrides):
    params = {
        "project": "NAVIG",
        "title": "Ship v1",
        "goal": "Ship the thing with proof",
        "phases": "build,ship",
        "workspace": tmp_path / "ws",
        "now": NOW,
    }
    params.update(overrides)
    return CP.create_campaign(store, **params)


def _task(store, **overrides):
    params = {
        "project": "NAVIG",
        "title": "Do the work",
        "now": NOW,
    }
    params.update(overrides)
    return engine.add_task(store, **params)


def test_create_campaign_is_planned_with_phases_and_budgets(store, tmp_path):
    row = _campaign(
        store,
        tmp_path,
        tokens=250_000,
        seconds=172_800,
        failures=3,
        verify="bun test",
    )
    assert row["id"] == "ship-v1"
    assert row["state"] == "planned"
    assert row["phase"] == "build"
    assert row["phases"] == ["build", "ship"]
    assert row["budgets"] == {"tokens": 250_000, "seconds": 172_800, "failures": 3}
    assert row["verify"] == "bun test"
    assert row["round"] == 0
    assert store.find_campaign("ship")["id"] == "ship-v1"
    assert store.find_campaign("Ship v1")["id"] == "ship-v1"


def test_start_attaches_explicit_tasks_to_the_current_phase(store, tmp_path):
    one = _task(store, title="Research the problem")
    two = _task(store, title="Draft the plan")
    row = _campaign(store, tmp_path)
    started = CP.start_campaign(store, row["id"], tasks=f"{one['id']},{two['id']}", now=NOW)
    assert started["campaign"]["state"] == "active"
    assert {task["id"] for task in started["attached_tasks"]} == {one["id"], two["id"]}
    assert store.get_task(one["id"])["campaign_id"] == row["id"]
    assert store.get_task(one["id"])["phase"] == "build"
    progress = CP.campaign_progress(store, store.get_campaign(row["id"]), now=NOW)
    assert progress["overall"] == {
        "total": 2,
        "done": 0,
        "open": 2,
        "snoozed": 0,
        "cancelled": 0,
        "percent": 0,
    }


def test_template_tasks_are_created_once_per_campaign(store, tmp_path):
    template = {
        "build": ["Research", {"title": "Draft", "priority": "high", "notes": "short"}],
        "ship": ["Publish"],
    }
    row = _campaign(store, tmp_path, template=template, start=True)
    tasks = store.campaign_tasks(row["id"])
    assert {(task["title"], task["phase"]) for task in tasks} == {
        ("Research", "build"),
        ("Draft", "build"),
        ("Publish", "ship"),
    }
    again = CP.start_campaign(store, row["id"], template=template, now=NOW)
    assert again["created_tasks"] == []
    assert len(store.campaign_tasks(row["id"])) == 3


def test_task_crud_accepts_campaign_and_phase_filters(store, tmp_path):
    row = _campaign(store, tmp_path, start=True)
    task = _task(store, title="Build it", campaign=row["id"], phase="build")
    other = _task(store, title="Ship it", campaign=row["id"], phase="ship")
    assert task["campaign_id"] == row["id"] and task["phase"] == "build"
    assert {row["id"] for row in store.list_tasks(campaign_id=row["id"])} == {
        other["id"],
        task["id"],
    }
    assert [row["id"] for row in store.list_tasks(campaign_id=row["id"], phase="ship")] == [
        other["id"]
    ]
    assert store.count_tasks(campaign_id=row["id"], phase="build") == 1

    moved = engine.update_task(store, task["id"], campaign=row["id"], phase="ship", now=NOW)
    assert moved["phase"] == "ship"
    cleared = engine.update_task(store, task["id"], campaign="", now=NOW)
    assert cleared["campaign_id"] is None and cleared["phase"] is None


def test_a_task_cannot_join_another_project_or_campaign(store, tmp_path):
    row = _campaign(store, tmp_path, start=True)
    schema_task = _task(store, project="SCHEMA", title="Schema work")
    with pytest.raises(engine.TasksError):
        engine.update_task(store, schema_task["id"], campaign=row["id"], now=NOW)
    other = _campaign(store, tmp_path, title="Other campaign", start=True)
    attached = _task(store, title="Attached", campaign=other["id"])
    with pytest.raises(CP.CampaignError):
        CP.attach_tasks(store, row["id"], [attached["id"]], now=NOW)


def test_advance_arms_a_planned_campaign_first(store, tmp_path):
    row = _campaign(store, tmp_path)  # planned
    moved = CP.advance_campaign(store, row["id"], now=NOW)
    assert moved["campaign"]["state"] == "active"
    assert moved["from"] == "build" and moved["to"] == "ship"


def test_advance_is_blocked_until_every_phase_task_is_done(store, tmp_path):
    row = _campaign(store, tmp_path, start=True)
    one = _task(store, title="One", campaign=row["id"])
    two = _task(store, title="Two", campaign=row["id"])

    with pytest.raises(CP.CampaignError) as blocked:
        CP.advance_campaign(store, row["id"], now=NOW)
    assert "task(s) left" in str(blocked.value)

    engine.complete_task(store, one["id"], now=NOW)
    with pytest.raises(CP.CampaignError):
        CP.advance_campaign(store, row["id"], now=NOW)

    engine.complete_task(store, two["id"], now=NOW)
    moved = CP.advance_campaign(store, row["id"], now=NOW)
    assert moved["from"] == "build" and moved["to"] == "ship"
    fresh = store.get_campaign(row["id"])
    assert fresh["phase"] == "ship" and fresh["state"] == "active"
    # The advance leaves a durable checkpoint, so completion is never checkpoint-less.
    assert fresh["checkpoint"]["round"] == 1
    assert fresh["checkpoint"]["status"] == "in_progress"
    kinds = [event["kind"] for event in store.list_events(campaign_id=row["id"])]
    assert "campaign.phase_advanced" in kinds
    assert "campaign.checkpoint" in kinds


def test_advance_on_the_final_phase_points_at_done(store, tmp_path):
    row = _campaign(store, tmp_path, phases="only", start=True)
    task = _task(store, title="Only task", campaign=row["id"], phase="only")
    engine.complete_task(store, task["id"], now=NOW)
    with pytest.raises(CP.CampaignError) as final:
        CP.advance_campaign(store, row["id"], now=NOW)
    assert "final phase" in str(final.value)
    CP.record_checkpoint(
        store, row["id"], status="done", done=["only task"], next=[], now=NOW
    )
    done = CP.complete_campaign(store, row["id"], now=NOW)
    assert done["campaign"]["state"] == "done"
    assert done["campaign"]["terminal"] == "done"


def test_no_checkpoint_is_a_done_blocker(store, tmp_path):
    row = _campaign(store, tmp_path, phases="only", start=True)
    task = _task(store, title="Only task", campaign=row["id"], phase="only")
    engine.complete_task(store, task["id"], now=NOW)
    with pytest.raises(CP.CampaignError) as blocker:
        CP.complete_campaign(store, row["id"], now=NOW)
    assert "no checkpoint" in str(blocker.value).lower()
    assert (
        store.get_campaign(row["id"])["state"] == "active"
    ), "a refused completion changes nothing"
    reasons = [
        event["detail"]
        for event in store.list_events(campaign_id=row["id"], kind="campaign.done_blocked")
    ]
    assert any("no-checkpoint" in detail for detail in reasons)


def test_a_blocked_checkpoint_blocks_the_campaign_and_completion(store, tmp_path):
    row = _campaign(store, tmp_path, start=True)
    result = CP.record_checkpoint(
        store,
        row["id"],
        status="blocked",
        next=["waiting for the API key"],
        risks=["no API key"],
        now=NOW,
    )
    fresh = result["campaign"]
    assert fresh["state"] == "blocked"
    assert fresh["terminal"] == "blocked"
    assert fresh["blocker"] == "no API key"
    with pytest.raises(CP.CampaignError) as blocked:
        CP.complete_campaign(store, row["id"], now=NOW)
    assert "blocked" in str(blocked.value).lower()


def test_cancelled_tasks_do_not_hold_a_phase_open(store, tmp_path):
    row = _campaign(store, tmp_path, phases="only", start=True)
    done = _task(store, title="Done", campaign=row["id"], phase="only")
    gone = _task(store, title="Gone", campaign=row["id"], phase="only")
    engine.complete_task(store, done["id"], now=NOW)
    engine.cancel_task(store, gone["id"], reason="not needed", now=NOW)
    progress = CP.campaign_progress(store, store.get_campaign(row["id"]), now=NOW)
    assert progress["overall"]["total"] == 1
    assert progress["overall"]["done"] == 1
    assert progress["overall"]["cancelled"] == 1
    CP.record_checkpoint(
        store, row["id"], status="done", done=["done"], next=[], now=NOW
    )
    assert CP.complete_campaign(store, row["id"], now=NOW)["campaign"]["state"] == "done"


def test_pause_and_resume_keep_the_campaign_journaled(store, tmp_path):
    row = _campaign(store, tmp_path, start=True)
    paused = CP.pause_campaign(store, row["id"], now=NOW)
    assert paused["state"] == "paused"
    resumed = CP.resume_campaign(store, row["id"], now=NOW)
    assert resumed["campaign"]["state"] == "active"
    assert [receipt["kind"] for receipt in CP.receipts(store, row["id"])] == [
        "start",
        "pause",
        "resume",
    ]


def test_overview_counts_campaigns(store, tmp_path):
    _campaign(store, tmp_path, start=True)
    _campaign(store, tmp_path, title="Blocked one", start=True)
    data = engine.overview(store, now=NOW)
    assert data["campaigns"]["total"] == 2
    assert data["campaigns"]["active"] == 2
