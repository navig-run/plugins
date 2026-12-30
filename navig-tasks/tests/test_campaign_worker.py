"""The headless campaign worker — claim, one action, budget, checkpoint, receipts.

Everything here is network-free: the agent runner is injected, the store is
SQLite in a temp dir, and a second ``TasksStore`` on the same file stands in for
a second cron process.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from typer.testing import CliRunner

from navig_tasks import campaign as CP
from navig_tasks import config as C
from navig_tasks import engine
from navig_tasks import worker as W
from navig_tasks.commands.tasks import tasks_app
from navig_tasks.store import TasksStore
from navig_tasks.timeutil import iso

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)

cli = CliRunner()


# ── helpers ─────────────────────────────────────────────────────────────────


def _config(**overrides):
    node = {
        "auto_run": True,
        "agent": "orchestrator",
        "timeout": 60,
        "lease_seconds": 600,
        "retry_after_seconds": 3600,
    }
    node.update(overrides)
    return {
        "automations": {
            "default_project": "NAVIG",
            "projects": {"NAVIG": {"title": "NAVIG"}},
            "agent": {"default": "orchestrator"},
            "campaigns": node,
        }
    }


def _settings(**overrides):
    settings = {
        "auto_run": True,
        "agent": "orchestrator",
        "timeout": 60,
        "lease_seconds": 600,
        "retry_after_seconds": 3600,
        "prompt": C.DEFAULT_CAMPAIGN_PROMPT,
    }
    settings.update(overrides)
    return settings


def _campaign(store, tmp_path, **overrides):
    params = {
        "project": "NAVIG",
        "title": "Ship v1",
        "goal": "Ship the thing with proof",
        "phases": "build,ship",
        "workspace": tmp_path / "ws",
        "start": True,
        "now": NOW,
    }
    params.update(overrides)
    return CP.create_campaign(store, **params)


def _task(store, campaign_row, title="Draft the notes"):
    return engine.add_task(
        store, project="NAVIG", title=title, campaign=campaign_row["id"], now=NOW
    )


def _ok(tokens=7, detail="did the work"):
    def runner(plan):
        return {"ok": True, "status": "agent_ran", "detail": detail, "tokens": tokens}

    return runner


def _fail(detail="agent exited 1"):
    def runner(plan):
        return {"ok": False, "status": "failed", "detail": detail}

    return runner


def _prompt_task(prompt: str) -> str:
    return prompt.split("Next task: ", 1)[1].splitlines()[0]


def _lease(campaign_id):
    return W.LEASE_KEY.format(campaign=campaign_id)


def _attempt(campaign_id, task_id):
    return W.ATTEMPT_KEY.format(campaign=campaign_id, task=task_id)


# ── config gate ─────────────────────────────────────────────────────────────


def test_campaigns_config_is_off_by_default_and_reads_a_string_boolean():
    """`navig config set … false` stores the string "false" — it must not opt in."""
    assert C.campaigns({})["auto_run"] is False
    assert C.campaigns({"campaigns": {"auto_run": True}})["auto_run"] is True
    assert C.campaigns({"campaigns": {"auto_run": "true"}})["auto_run"] is True
    assert C.campaigns({"campaigns": {"auto_run": "false"}})["auto_run"] is False
    assert C.campaigns({"campaigns": {}})["retry_after_seconds"] == 3600
    assert C.campaigns({"campaigns": {}})["prompt"] == C.DEFAULT_CAMPAIGN_PROMPT
    clamped = C.campaigns(
        {"campaigns": {"timeout": 5, "retry_after_seconds": 1, "agent": "builder"}}
    )
    assert clamped["timeout"] == 30
    assert clamped["retry_after_seconds"] == 60
    assert clamped["agent"] == "builder"


def test_the_worker_is_off_until_the_operator_opts_in(store, tmp_path):
    row = _campaign(store, tmp_path)
    _task(store, row)
    seen = []
    result = W.run_once(
        store,
        now=NOW,
        config=_config(auto_run=False),
        agent_runner=lambda plan: seen.append(plan) or {"ok": True},
    )
    assert result["status"] == "disabled"
    assert W.OPT_IN_KEY in result["reason"]
    assert result["claimed"] is False
    assert seen == []
    fresh = store.get_campaign(row["id"])
    assert fresh["state"] == "active"
    assert fresh["round"] == 0
    assert store.get_claim(_lease(row["id"])) is None


def test_a_string_false_in_config_is_not_opt_in(store, tmp_path):
    row = _campaign(store, tmp_path)
    _task(store, row)
    result = W.run_once(
        store, now=NOW, config=_config(auto_run="false"), agent_runner=_ok()
    )
    assert result["status"] == "disabled"
    assert store.get_campaign(row["id"])["used"]["tokens"] == 0


# ── one action, one claim ───────────────────────────────────────────────────


def test_one_invocation_runs_one_action_and_records_usage_checkpoint_and_receipt(
    store, tmp_path
):
    row = _campaign(store, tmp_path, tokens=100)
    task = _task(store, row)
    seen = []

    def agent(plan):
        seen.append(plan)
        return {
            "ok": True,
            "status": "agent_ran",
            "detail": "wrote the draft",
            "tokens": 42,
        }

    result = W.run_once(store, now=NOW, config=_config(), agent_runner=agent)

    assert result["status"] == "ran"
    assert result["campaign"] == row["id"]
    assert result["task"] == task["id"]
    assert result["phase"] == "build"
    assert len(seen) == 1, "one action per invocation"
    assert seen[0]["agent_id"] == "orchestrator"
    assert "Draft the notes" in seen[0]["prompt"]
    assert "Ship the thing with proof" in seen[0]["prompt"]

    fresh = store.get_campaign(row["id"])
    assert fresh["used"] == {"tokens": 42, "failures": 0}
    assert fresh["checkpoint"]["round"] == 1
    assert fresh["checkpoint"]["status"] == "in_progress"
    assert fresh["checkpoint"]["next"] == [f"{task['id']}: Draft the notes"]
    assert fresh["checkpoint"]["evidence"]
    checkpoint_file = (
        tmp_path / "ws" / ".navig" / "campaigns" / row["id"] / "checkpoint-1.json"
    )
    assert checkpoint_file.exists()

    assert result["checkpoint"]["round"] == 1
    assert result["checkpoint"]["path"] == str(checkpoint_file)
    assert result["receipt"]["kind"] == "agent_run"
    assert result["receipt"]["outcome"] == "succeeded"
    journal = fresh["receipts"]
    assert journal[-1]["kind"] == "agent_run"
    assert journal[-1]["metadata"]["worker"] is True
    assert journal[-1]["metadata"]["task"] == task["id"]
    assert journal[-1]["metadata"]["source"] == "navig-tasks"

    # A second pass inside the retry window does nothing: the same task is not
    # re-run, so one invocation stayed one action.
    second = W.run_once(
        store, now=NOW + timedelta(seconds=60), config=_config(), agent_runner=agent
    )
    assert second["status"] == "skipped"
    assert "retry window" in second["reason"]
    assert len(seen) == 1


def test_the_worker_rotates_through_the_phase(store, tmp_path):
    row = _campaign(store, tmp_path)
    _task(store, row, "First")
    _task(store, row, "Second")
    ran: list[str] = []

    def agent(plan):
        ran.append(_prompt_task(plan["prompt"]))
        return {"ok": True, "status": "agent_ran", "detail": "ran", "tokens": 1}

    W.run_once(store, now=NOW, config=_config(), agent_runner=agent)
    W.run_once(
        store, now=NOW + timedelta(minutes=1), config=_config(), agent_runner=agent
    )

    assert len(ran) == 2
    assert set(ran) == {"First", "Second"}, "a second pass picks the other task"


def test_two_workers_one_wins_the_campaign_claim(store, tmp_path):
    """A second process on the same database cannot work a claimed campaign."""
    row = _campaign(store, tmp_path)
    _task(store, row)
    other_process = TasksStore(store.db_path)
    key = _lease(row["id"])
    cutoff = iso(NOW - timedelta(seconds=600))

    assert other_process.claim_lease(key, iso(NOW), cutoff) is True
    # The loser of the atomic claim sees it held, even with the same clock.
    assert store.claim_lease(key, iso(NOW), cutoff) is False

    seen = []
    result = W.run_once(
        store,
        now=NOW,
        config=_config(),
        agent_runner=lambda plan: seen.append(plan) or {"ok": True},
    )
    assert result["status"] == "skipped"
    assert "another worker holds this campaign's claim" in result["reason"]
    assert seen == []
    assert store.get_campaign(row["id"])["round"] == 0

    # A crashed worker's lease expires, and the next pass takes the campaign.
    later = NOW + timedelta(seconds=601)
    reclaimed = W.run_once(store, now=later, config=_config(), agent_runner=_ok())
    assert reclaimed["status"] == "ran"


def test_a_finished_pass_releases_the_lease_so_the_next_pass_can_work(store, tmp_path):
    row = _campaign(store, tmp_path)
    _task(store, row, "First")
    _task(store, row, "Second")
    first = W.run_once(store, now=NOW, config=_config(), agent_runner=_ok())
    assert first["status"] == "ran"
    assert store.get_claim(_lease(row["id"])) is None

    second = W.run_once(
        store, now=NOW + timedelta(minutes=1), config=_config(), agent_runner=_ok()
    )
    assert second["status"] == "ran"
    assert second["task"] != first["task"]


# ── state gates ─────────────────────────────────────────────────────────────


def test_a_paused_campaign_is_skipped_with_the_reason(store, tmp_path):
    row = _campaign(store, tmp_path)
    _task(store, row)
    CP.pause_campaign(store, row["id"], now=NOW)
    seen = []
    result = W.run_once(
        store,
        campaign=row["id"],
        now=NOW,
        config=_config(),
        agent_runner=lambda plan: seen.append(plan) or {"ok": True},
    )
    assert result["status"] == "skipped"
    assert "paused" in result["reason"]
    assert seen == []
    assert store.list_events(campaign_id=row["id"], kind="campaign.worker_skipped")


def test_a_pause_that_lands_after_the_claim_stops_the_run(store, tmp_path, monkeypatch):
    """The claim and the run are not one transaction — the state is re-read."""
    row = _campaign(store, tmp_path)
    _task(store, row)
    seen = []
    real_claim = W._claim_lease
    lease = _lease(row["id"])

    def claim_then_pause(*args, **kwargs):
        won = real_claim(*args, **kwargs)
        if won and args[1] == lease:
            CP.pause_campaign(store, row["id"], now=NOW)
        return won

    monkeypatch.setattr(W, "_claim_lease", claim_then_pause)
    result = W.run_once(
        store,
        now=NOW,
        config=_config(),
        agent_runner=lambda plan: seen.append(plan) or {"ok": True},
    )
    assert result["status"] == "skipped"
    assert "paused" in result["reason"]
    assert seen == []
    assert store.get_campaign(row["id"])["used"] == {"tokens": 0, "failures": 0}


def test_a_blocked_campaign_is_skipped_without_running(store, tmp_path):
    row = _campaign(store, tmp_path)
    _task(store, row)
    CP.record_checkpoint(
        store,
        row["id"],
        status="blocked",
        risks=["the API contract is unclear"],
        now=NOW,
    )
    seen = []
    result = W.run_once(
        store,
        campaign=row["id"],
        now=NOW,
        config=_config(),
        agent_runner=lambda plan: seen.append(plan) or {"ok": True},
    )
    assert result["status"] == "skipped"
    assert "blocked" in result["reason"]
    assert "API contract" in result["reason"]
    assert seen == []


def test_a_done_campaign_is_skipped(store, tmp_path):
    row = _campaign(store, tmp_path, phases="only")
    task = _task(store, row)
    engine.complete_task(store, task["id"], now=NOW)
    CP.record_checkpoint(store, row["id"], status="done", next=[], now=NOW)
    CP.complete_campaign(store, row["id"], now=NOW)
    result = W.run_once(
        store, campaign=row["id"], now=NOW, config=_config(), agent_runner=_ok()
    )
    assert result["status"] == "skipped"
    assert "done" in result["reason"]


def test_an_exhausted_budget_is_refused_before_anything_spawns(store, tmp_path):
    row = _campaign(store, tmp_path, tokens=10)
    _task(store, row)
    store.update_campaign(row["id"], {"used": {"tokens": 10, "failures": 0}})
    seen = []
    result = W.run_once(
        store,
        now=NOW,
        config=_config(),
        agent_runner=lambda plan: seen.append(plan) or {"ok": True},
    )
    assert result["status"] == "refused"
    assert result["blocker"] == "budget-token"
    assert seen == [], "the budget is checked before the agent spawns"

    fresh = store.get_campaign(row["id"])
    assert fresh["state"] == "blocked"
    assert fresh["terminal"] == "budget"
    assert fresh["checkpoint"]["status"] == "blocked", "the refusal checkpoints first"

    kinds = [event["kind"] for event in store.list_events(campaign_id=row["id"])]
    assert "campaign.worker_claimed" in kinds
    assert "campaign.worker_refused" in kinds
    assert "campaign.budget_refused" in kinds
    assert any(receipt["kind"] == "budget_refusal" for receipt in fresh["receipts"])


def test_a_failing_run_increments_the_streak_and_blocks_at_the_cap(store, tmp_path):
    row = _campaign(store, tmp_path, failures=1)
    task = _task(store, row)
    result = W.run_once(store, now=NOW, config=_config(), agent_runner=_fail())

    assert result["status"] == "ran"
    assert result["result"]["ok"] is False
    fresh = store.get_campaign(row["id"])
    assert fresh["used"]["failures"] == 1, "a failed run is not silently forgotten"
    assert fresh["state"] == "blocked"
    assert fresh["terminal"] == "budget"
    assert fresh["blocker"] == "failure-streak"
    assert result["blocked_after"] is True

    kinds = [event["kind"] for event in store.list_events(campaign_id=row["id"])]
    assert "campaign.usage" in kinds
    assert "campaign.budget_exhausted" in kinds
    assert "campaign.worker_run" in kinds
    # The engine's refusal checkpoint is the record; the worker journals the run
    # but does not overwrite that blocked checkpoint with an in-progress one.
    assert fresh["checkpoint"]["status"] == "blocked"
    assert any(
        receipt["kind"] == "agent_run" and receipt["outcome"] == "failed"
        for receipt in fresh["receipts"]
    )
    assert store.get_claim(_attempt(row["id"], task["id"])) is not None


def test_a_budget_race_after_the_claim_refuses_and_journals_no_run(
    store, tmp_path, monkeypatch
):
    """Another process can spend the budget between the pre-check and the run."""
    row = _campaign(store, tmp_path, tokens=100)
    task = _task(store, row)

    async def raced(action, context, *, store, now, config, agent_runner):
        return {
            "ok": False,
            "status": "blocked",
            "detail": "campaign cannot run agent_run: the token budget is exhausted",
            "blocker": "budget-token",
            "campaign": row["id"],
        }

    monkeypatch.setattr("navig_tasks.actions.execute_action", raced)
    result = W.run_once(store, now=NOW, config=_config(), agent_runner=_ok())

    assert result["status"] == "refused"
    assert result["blocker"] == "budget-token"
    fresh = store.get_campaign(row["id"])
    assert [receipt["kind"] for receipt in fresh["receipts"]] == ["start"], (
        "nothing ran, so no agent_run receipt is journaled"
    )
    assert store.get_claim(_attempt(row["id"], task["id"])) is None, (
        "the attempt window is freed — the task never ran"
    )
    assert store.list_events(campaign_id=row["id"], kind="campaign.worker_refused")


def test_a_successful_run_resets_the_failure_streak(store, tmp_path):
    row = _campaign(store, tmp_path, failures=3)
    store.update_campaign(row["id"], {"used": {"tokens": 0, "failures": 2}})
    _task(store, row)
    result = W.run_once(store, now=NOW, config=_config(), agent_runner=_ok())
    assert result["status"] == "ran"
    assert store.get_campaign(row["id"])["used"] == {"tokens": 7, "failures": 0}


# ── dry run ─────────────────────────────────────────────────────────────────


def test_a_dry_run_claims_runs_and_records_nothing(store, tmp_path):
    row = _campaign(store, tmp_path)
    task = _task(store, row)
    before_events = len(store.list_events(campaign_id=row["id"]))
    seen = []

    result = W.run_once(
        store,
        dry_run=True,
        now=NOW,
        config=_config(auto_run=False),
        agent_runner=lambda plan: seen.append(plan) or {"ok": True},
    )

    assert result["status"] == "planned"
    assert result["campaign"] == row["id"]
    assert result["task"] == task["id"]
    assert "Draft the notes" in result["action"]["prompt"]
    assert seen == [], "a dry run never spawns"
    assert len(store.list_events(campaign_id=row["id"])) == before_events
    assert store.get_claim(_lease(row["id"])) is None
    assert store.get_claim(_attempt(row["id"], task["id"])) is None
    fresh = store.get_campaign(row["id"])
    assert fresh["round"] == 0
    assert fresh["used"] == {"tokens": 0, "failures": 0}
    assert [receipt["kind"] for receipt in fresh["receipts"]] == ["start"]


def test_a_dry_run_reports_an_exhausted_budget_instead_of_promising_a_run(
    store, tmp_path
):
    row = _campaign(store, tmp_path, tokens=5)
    _task(store, row)
    store.update_campaign(row["id"], {"used": {"tokens": 5, "failures": 0}})
    result = W.run_once(store, dry_run=True, now=NOW, config=_config())
    assert result["status"] == "skipped"
    assert "budget is exhausted" in result["reason"]
    assert result["would_refuse"] is True


# ── phase advance ───────────────────────────────────────────────────────────


def test_the_worker_does_not_advance_while_the_phase_has_open_work(store, tmp_path):
    row = _campaign(store, tmp_path)
    _task(store, row)
    result = W.run_once(store, now=NOW, config=_config(), agent_runner=_ok())
    assert result["status"] == "ran"
    assert result["advanced_to"] is None
    assert "1 task(s) left" in result["advance_blocker"]
    assert store.get_campaign(row["id"])["phase"] == "build"


def test_the_worker_advances_when_the_phase_gate_allows(store, tmp_path):
    row = _campaign(store, tmp_path)
    task = _task(store, row)

    def agent(plan):
        # The agent finished its one task through the plugin, so the phase gate
        # is satisfied when the worker checks it after the run.
        engine.complete_task(store, task["id"], now=NOW)
        return {
            "ok": True,
            "status": "agent_ran",
            "detail": "finished it",
            "tokens": 3,
        }

    result = W.run_once(store, now=NOW, config=_config(), agent_runner=agent)
    assert result["status"] == "ran"
    assert result["advanced_to"] == "ship"
    fresh = store.get_campaign(row["id"])
    assert fresh["phase"] == "ship"
    assert fresh["checkpoint"]["round"] >= 2, "the advance recorded its own checkpoint"
    assert any(
        receipt["kind"] == "agent_run" and receipt["outcome"] == "succeeded"
        for receipt in fresh["receipts"]
    )
    kinds = [event["kind"] for event in store.list_events(campaign_id=row["id"])]
    assert "campaign.phase_advanced" in kinds
    assert "campaign.worker_advanced" in kinds


def test_a_phase_with_no_open_task_advances_without_spending_an_action(store, tmp_path):
    row = _campaign(store, tmp_path)
    task = _task(store, row)
    engine.complete_task(store, task["id"], now=NOW)
    seen = []
    result = W.run_once(
        store,
        now=NOW,
        config=_config(),
        agent_runner=lambda plan: seen.append(plan) or {"ok": True},
    )
    assert result["status"] == "advanced"
    assert result["advanced_to"] == "ship"
    assert seen == []


def test_the_final_phase_reports_its_gate_instead_of_completing(store, tmp_path):
    row = _campaign(store, tmp_path, phases="only")
    task = _task(store, row)
    engine.complete_task(store, task["id"], now=NOW)
    result = W.run_once(store, now=NOW, config=_config(), agent_runner=_ok())
    assert result["status"] == "skipped"
    assert "final phase" in (result["advance_blocker"] or "")
    assert store.get_campaign(row["id"])["state"] == "active", (
        "completion stays an operator decision"
    )


# ── the approval gate ───────────────────────────────────────────────────────


def test_the_worker_never_creates_an_approval_and_only_runs_agent_run(store, tmp_path):
    row = _campaign(store, tmp_path, tokens=100)
    _task(store, row)
    result = W.run_once(store, now=NOW, config=_config(), agent_runner=_ok())
    assert result["action"]["kind"] == "agent_run"
    assert store.list_approvals(status=None) == []
    kinds = [event["kind"] for event in store.list_events(campaign_id=row["id"])]
    assert "approval.created" not in kinds
    assert "action.pending_approval" not in kinds


# ── the CLI ─────────────────────────────────────────────────────────────────


def test_the_worker_cli_is_off_by_default(bound_store, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "navig_tasks.config.campaigns", lambda config=None: _settings(auto_run=False)
    )
    _campaign(bound_store, tmp_path)
    result = cli.invoke(tasks_app, ["worker", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "disabled"
    assert "auto_run" in payload["reason"]


def test_the_worker_cli_runs_one_action_and_prints_the_json(
    bound_store, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "navig_tasks.config.campaigns", lambda config=None: _settings()
    )
    row = _campaign(bound_store, tmp_path, tokens=50)
    _task(bound_store, row)
    seen = []

    async def fake_agent_run(node, context, *, config, runner, dry_run):
        seen.append(node)
        return {"ok": True, "status": "agent_ran", "detail": "cli run", "tokens": 5}

    monkeypatch.setattr("navig_tasks.actions._agent_run", fake_agent_run)

    result = cli.invoke(tasks_app, ["worker", "--once", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "ran"
    assert payload["campaign"] == row["id"]
    assert payload["result"]["tokens"] == 5
    assert len(seen) == 1
    assert bound_store.get_campaign(row["id"])["used"]["tokens"] == 5


def test_the_worker_cli_dry_run_prints_the_plan_without_running(bound_store, tmp_path):
    row = _campaign(bound_store, tmp_path)
    _task(bound_store, row)
    result = cli.invoke(tasks_app, ["worker", "--dry-run", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "planned"
    assert payload["task"]
    assert bound_store.get_campaign(row["id"])["round"] == 0
