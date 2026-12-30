"""Approval gating, shell allowlist/dry-run and the draft-never-sends promise."""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from navig_tasks import actions as A
from navig_tasks import engine

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


class Sender:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object, object]] = []

    async def __call__(self, chat_id, screen, context):
        self.calls.append((str(chat_id), screen, context))
        return {"message_id": len(self.calls)}


def _past(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _action(**config):
    return {"id": "a-test", "kind": config.pop("kind", "notify_telegram"), "config": config}


def test_the_approval_matrix_is_conservative():
    assert A.requires_approval({"kind": "notify_telegram", "config": {}}) is False
    assert A.requires_approval({"kind": "notify_telegram", "config": {"requires_approval": True}})
    for kind in ("email_draft", "agent_run", "http", "shell"):
        assert A.requires_approval({"kind": kind, "config": {}}) is True


def test_shell_is_blocked_unless_the_exact_command_is_allowlisted(store, automations):
    action = _action(kind="shell", command="rm -rf /")
    result = asyncio.run(
        A.execute_action(action, {}, store=store, config=automations, now=NOW)
    )
    assert result["ok"] is False
    assert result["status"] == "blocked"
    assert "allowlist" in result["detail"]


def test_shell_stays_a_dry_run_until_the_operator_turns_it_off(store, automations):
    action = _action(kind="shell", command="echo hello")
    result = asyncio.run(
        A.execute_action(action, {}, store=store, config=automations, now=NOW)
    )
    assert result["ok"] is True
    assert result["status"] == "dry_run"


def test_a_risky_action_fires_as_a_pending_approval_and_runs_only_after_approve(
    store, automations
):
    automations["automations"]["shell"] = {"dry_run": False, "allowlist": ["echo hello"]}
    trigger = engine.add_trigger(
        store, project="NAVIG", kind="cron", schedule="*/5 * * * *",
        config={}, now=NOW, config_root=automations,
    )
    engine.add_action(
        store, trigger=trigger["id"], kind="shell", config={"command": "echo hello"},
        now=NOW, config_root=automations,
    )
    store.update_trigger(trigger["id"], {"next_run": _past(NOW.replace(minute=0))})
    sender = Sender()

    tick = asyncio.run(
        engine.tick(store, now=NOW, config=automations, sender=sender, chat="1")
    )
    assert tick["approvals"] == 1
    approvals = store.list_approvals(status="pending")
    assert len(approvals) == 1
    approval = approvals[0]
    assert approval["kind"] == "shell"
    screen = sender.calls[0][1]
    callbacks = [button.callback_data for row in screen.rows for button in row]
    assert f"cd:tsk:approve:{approval['id']}" in callbacks

    ran: list[dict] = []

    async def runner(plan):
        ran.append(plan)
        return {"ok": True, "status": "ran", "detail": "hello"}

    row = asyncio.run(A.approve(store, approval["id"], config=automations, shell_runner=runner))
    assert row["status"] == "executed"
    assert ran == [{"command": "echo hello", "dry_run": False}]

    # Idempotent: a second approve is a read, not a second command.
    again = asyncio.run(A.approve(store, approval["id"], config=automations, shell_runner=runner))
    assert again["status"] == "executed"
    assert len(ran) == 1


def test_the_card_approve_button_executes_the_snapshot(bound_store, automations, monkeypatch):
    from navig.telegram.cards import Action

    from navig_tasks import telegram_cards

    monkeypatch.setattr(
        A.C, "shell", lambda config=None: {"dry_run": True, "allowlist": ["echo hello"]}
    )
    trigger = engine.add_trigger(
        bound_store, project="NAVIG", kind="cron", schedule="*/5 * * * *",
        config={}, now=NOW, config_root=automations,
    )
    action = engine.add_action(
        bound_store, trigger=trigger["id"], kind="shell", config={"command": "echo hello"},
        now=NOW, config_root=automations,
    )
    approval = A.create_approval(bound_store, action, trigger, {"project": "navig"}, now=NOW)
    # The default config keeps shell a dry run, so this exercises the card path
    # without starting a process.
    screen = asyncio.run(
        telegram_cards.handle(
            Action(
                prefix="tsk", action="approve", key=approval["id"],
                chat_id=1, message_id=2,
            )
        )
    )
    assert "Approved" in screen.title
    row = bound_store.get_approval(approval["id"])
    assert row["status"] == "executed"
    assert row["result"]["status"] == "dry_run"


def test_reject_prevents_execution(store, automations):
    trigger = engine.add_trigger(
        store, project="NAVIG", kind="cron", schedule="*/5 * * * *",
        config={}, now=NOW, config_root=automations,
    )
    engine.add_action(
        store, trigger=trigger["id"], kind="http",
        config={"url": "https://example.test/hook"}, now=NOW, config_root=automations,
    )
    store.update_trigger(trigger["id"], {"next_run": _past(NOW.replace(minute=0))})
    asyncio.run(engine.tick(store, now=NOW, config=automations, sender=Sender(), chat="1"))
    approval = store.list_approvals(status="pending")[0]
    A.reject(store, approval["id"], reason="not today", now=NOW)
    with pytest.raises(A.ActionError):
        asyncio.run(A.approve(store, approval["id"], config=automations))
    assert store.get_approval(approval["id"])["status"] == "rejected"


def test_an_email_draft_is_written_and_marked_never_sent(store, automations, monkeypatch):
    monkeypatch.setitem(sys.modules, "navig_email", None)
    action = _action(
        kind="email_draft", to="supplier@example.test", subject="Re: project",
        body="Hello, here is the update.",
    )
    result = asyncio.run(
        A.execute_action(
            action, {"project": "navig", "project_title": "NAVIG"}, store=store,
            config=automations, now=NOW,
        )
    )
    assert result["ok"] is True
    assert result["status"] == "drafted"
    path = Path(result["path"])
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    assert "X-NAVIG-Sent: false" in text
    assert "supplier@example.test" in text


def test_an_injected_email_drafter_is_used_and_never_told_to_send(store, automations):
    seen: list[dict] = []

    def drafter(payload):
        seen.append(payload)
        return {"ok": True, "status": "drafted", "detail": "draft job 1"}

    action = _action(kind="email_draft", to="a@b.test", subject="s", body="b")
    result = asyncio.run(
        A.execute_action(action, {}, store=store, config=automations, now=NOW, email_drafter=drafter)
    )
    assert result["status"] == "drafted"
    assert seen[0]["to"] == "a@b.test"
    assert "send" not in seen[0]


def test_http_and_agent_run_execute_through_injected_runners(store, automations):
    calls: list[tuple] = []

    def client(method, url, body, headers, timeout):
        calls.append((method, url, body))
        return {"ok": True, "status": 200, "body": "ok"}

    async def runner(plan):
        calls.append(("agent", plan["agent_id"], plan["prompt"]))
        return {"ok": True, "status": "agent_ran", "detail": "done"}

    http_result = asyncio.run(
        A.execute_action(
            _action(kind="http", url="https://example.test/hook", body={"x": 1}),
            {}, store=store, config=automations, now=NOW, http_client=client,
        )
    )
    agent_result = asyncio.run(
        A.execute_action(
            _action(kind="agent_run", prompt="Review {task_title}", agent="reviewer"),
            {"task_title": "Reply to the supplier"}, store=store, config=automations, now=NOW,
            agent_runner=runner,
        )
    )
    assert http_result["ok"] is True
    assert agent_result["ok"] is True
    assert calls[0][0] == "POST"
    assert calls[1] == ("agent", "reviewer", "Review Reply to the supplier")
