"""Verifier exit codes/timeout and campaign budget enforcement on agent_run."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from navig_tasks import actions as A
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


def test_verifier_exit_zero_is_a_pass_and_a_receipt(store, tmp_path):
    row = _campaign(store, tmp_path)
    seen: list[dict] = []

    def runner(plan):
        seen.append(plan)
        return {"ok": True, "exit_code": 0, "output_tail": "1 passed"}

    result = CP.verify_campaign(store, row["id"], command="prove it", runner=runner, now=NOW)
    assert result["verify"]["ok"] is True
    assert result["verify"]["exit_code"] == 0
    assert seen[0]["command"] == "prove it"
    assert seen[0]["cwd"] == str(tmp_path / "ws")
    assert result["receipt"]["outcome"] == "succeeded"
    assert result["receipt"]["kind"] == "verify"
    assert store.list_events(campaign_id=row["id"], kind="campaign.verified")[0]["status"] == "ok"


def test_verifier_nonzero_exit_refuses_with_the_output_tail(store, tmp_path):
    row = _campaign(store, tmp_path)

    def runner(plan):
        return {"ok": False, "exit_code": 3, "output_tail": "3 tests failed"}

    result = CP.verify_campaign(store, row["id"], command="prove it", runner=runner, now=NOW)
    assert result["verify"]["ok"] is False
    assert result["verify"]["exit_code"] == 3
    assert result["verify"]["output_tail"] == "3 tests failed"
    assert result["receipt"]["outcome"] == "failed"
    assert store.list_events(campaign_id=row["id"], kind="campaign.verified")[0]["status"] == "failed"


def test_verifier_timeout_is_recorded_as_timed_out(store, tmp_path):
    row = _campaign(store, tmp_path)

    def runner(plan):
        return {"ok": False, "exit_code": None, "timed_out": True, "output_tail": "timed out"}

    result = CP.verify_campaign(store, row["id"], command="prove it", runner=runner, now=NOW)
    assert result["verify"]["timed_out"] is True
    assert result["receipt"]["outcome"] == "timed_out"


def test_advance_uses_the_verifier_when_tasks_are_still_open(store, tmp_path):
    row = _campaign(store, tmp_path, verify="prove it")
    engine.add_task(store, project="NAVIG", title="Unfinished", campaign=row["id"], now=NOW)

    def fail(plan):
        return {"ok": False, "exit_code": 2, "output_tail": "not yet"}

    with pytest.raises(CP.CampaignError) as refused:
        CP.advance_campaign(store, row["id"], runner=fail, now=NOW)
    assert "verifier refused" in str(refused.value)
    assert store.get_campaign(row["id"])["phase"] == "build"
    assert store.list_events(campaign_id=row["id"], kind="campaign.advance_blocked")

    def pass_(plan):
        return {"ok": True, "exit_code": 0, "output_tail": "ok"}

    moved = CP.advance_campaign(store, row["id"], runner=pass_, now=NOW)
    assert moved["to"] == "ship"


def test_a_campaign_without_a_verifier_cannot_run_one(store, tmp_path):
    row = _campaign(store, tmp_path)
    with pytest.raises(CP.CampaignError) as missing:
        CP.verify_campaign(store, row["id"], now=NOW)
    assert "no verifier" in str(missing.value).lower()


def test_completion_always_runs_the_configured_verifier(store, tmp_path):
    row = _campaign(store, tmp_path, phases="only", verify="prove it")
    task = engine.add_task(
        store, project="NAVIG", title="Only task", campaign=row["id"], now=NOW
    )
    engine.complete_task(store, task["id"], now=NOW)
    CP.record_checkpoint(store, row["id"], status="done", next=[], now=NOW)

    with pytest.raises(CP.CampaignError) as refused:
        CP.complete_campaign(
            store,
            row["id"],
            runner=lambda plan: {"ok": False, "exit_code": 2, "output_tail": "proof broke"},
            now=NOW,
        )
    assert "verifier refused completion" in str(refused.value)
    assert store.get_campaign(row["id"])["state"] == "active"

    done = CP.complete_campaign(
        store,
        row["id"],
        runner=lambda plan: {"ok": True, "exit_code": 0},
        now=NOW,
    )
    assert done["campaign"]["state"] == "done"


def test_a_taskless_campaign_still_needs_its_verifier(store, tmp_path):
    row = _campaign(store, tmp_path, phases="only", verify="prove it")
    CP.record_checkpoint(store, row["id"], status="done", next=[], now=NOW)
    with pytest.raises(CP.CampaignError):
        CP.complete_campaign(
            store,
            row["id"],
            runner=lambda plan: {"ok": False, "exit_code": 1},
            now=NOW,
        )


def _agent_action():
    return {
        "id": "a-test",
        "kind": "agent_run",
        "config": {"prompt": "do the work", "agent": "orchestrator"},
    }


def test_an_exhausted_token_budget_refuses_agent_run_before_it_spawns(store, tmp_path):
    row = _campaign(store, tmp_path, tokens=10)
    task = engine.add_task(store, project="NAVIG", title="Run it", campaign=row["id"], now=NOW)
    store.update_campaign(row["id"], {"used": {"tokens": 10, "failures": 0}})
    ran: list[dict] = []

    def runner(plan):
        ran.append(plan)
        return {"ok": True, "tokens": 5}

    result = asyncio.run(
        A.execute_action(
            _agent_action(),
            {"campaign_id": row["id"], "task": task["id"], "project": "navig"},
            store=store,
            agent_runner=runner,
            now=NOW,
        )
    )
    assert ran == [], "an exhausted campaign never spawns the agent"
    assert result["ok"] is False
    assert result["status"] == "blocked"
    assert result["blocker"] == "budget-token"
    assert "cannot run agent_run" in result["detail"]

    fresh = store.get_campaign(row["id"])
    assert fresh["state"] == "blocked"
    assert fresh["terminal"] == "budget"
    assert fresh["blocker"] == "budget-token"
    assert fresh["checkpoint"]["status"] == "blocked"
    kinds = [event["kind"] for event in store.list_events(campaign_id=row["id"])]
    assert "campaign.checkpoint" in kinds
    assert "campaign.budget_refused" in kinds
    assert "action.budget_blocked" in kinds
    assert any(receipt["kind"] == "budget_refusal" for receipt in CP.receipts(store, row["id"]))


def test_an_exhausted_failure_budget_blocks_the_next_run(store, tmp_path):
    row = _campaign(store, tmp_path, failures=1)
    store.update_campaign(row["id"], {"used": {"tokens": 0, "failures": 1}})
    result = asyncio.run(
        A.execute_action(
            _agent_action(),
            {"campaign_id": row["id"]},
            store=store,
            agent_runner=lambda plan: {"ok": True},
            now=NOW,
        )
    )
    assert result["blocker"] == "failure-streak"
    assert store.get_campaign(row["id"])["terminal"] == "budget"


def test_a_within_budget_agent_run_is_accounted(store, tmp_path):
    row = _campaign(store, tmp_path, tokens=100)

    def runner(plan):
        return {"ok": True, "status": "agent_ran", "detail": "done", "tokens": 42}

    result = asyncio.run(
        A.execute_action(
            _agent_action(),
            {"campaign_id": row["id"], "project": "navig"},
            store=store,
            agent_runner=runner,
            now=NOW,
        )
    )
    assert result["ok"] is True
    fresh = store.get_campaign(row["id"])
    assert fresh["state"] == "active"
    assert fresh["used"]["tokens"] == 42
    usage = store.list_events(campaign_id=row["id"], kind="campaign.usage")
    assert usage and "42" in usage[0]["detail"]


def test_crossing_the_cap_while_accounting_blocks_and_checkpoints(store, tmp_path):
    row = _campaign(store, tmp_path, tokens=10)

    def runner(plan):
        return {"ok": True, "tokens": 15}

    asyncio.run(
        A.execute_action(
            _agent_action(),
            {"campaign_id": row["id"]},
            store=store,
            agent_runner=runner,
            now=NOW,
        )
    )
    fresh = store.get_campaign(row["id"])
    assert fresh["state"] == "blocked" and fresh["terminal"] == "budget"
    assert fresh["checkpoint"]["status"] == "blocked"
    assert store.list_events(campaign_id=row["id"], kind="campaign.budget_exhausted")


def test_the_trigger_path_blocks_before_creating_an_approval(store, tmp_path, automations):
    row = _campaign(store, tmp_path, tokens=10)
    store.update_campaign(row["id"], {"used": {"tokens": 10, "failures": 0}})
    task = engine.add_task(store, project="NAVIG", title="Run it", campaign=row["id"], now=NOW)
    trigger = engine.add_trigger(
        store, project="NAVIG", kind="task_due", config={}, now=NOW, config_root=automations
    )
    engine.add_action(
        store, trigger=trigger["id"], kind="agent_run",
        config={"prompt": "do it"}, now=NOW, config_root=automations,
    )
    result = asyncio.run(
        engine.fire_trigger(
            store,
            trigger,
            now=NOW,
            context=engine.FireContext(
                project_id="navig", trigger=trigger, task=task, campaign=row
            ),
            config=automations,
        )
    )
    assert result["actions"][0]["status"] == "blocked"
    assert result["actions"][0]["blocker"] == "budget-token"
    assert store.list_approvals(status="pending") == []
