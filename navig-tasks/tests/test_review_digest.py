"""The review loop: digest shape, card buttons and the in-chat decisions."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from navig.telegram.cards import Action

from navig_tasks import engine, review
from navig_tasks import telegram_cards

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


class Sender:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object, object]] = []

    async def __call__(self, chat_id, screen, context):
        self.calls.append((str(chat_id), screen, context))
        return {"message_id": 77}


def _task(store, automations, **kwargs):
    params = {"project": "NAVIG", "title": "Task", "now": NOW, "config": automations}
    params.update(kwargs)
    return engine.add_task(store, **params)


def _key(store, task):
    return telegram_cards._task_key(store.get_task(task["id"]))


def test_digest_groups_due_overdue_and_expiring_snoozes(store, automations):
    overdue = _task(store, automations, title="Reply to the supplier", due="2026-10-20 09:00")
    _task(store, automations, title="Write to three people", due="2026-10-21 18:00")
    snoozed = _task(store, automations, title="Renew domain", due="2026-10-30 09:00")
    engine.snooze_task(store, snoozed["id"], duration="2h", now=NOW)
    _task(store, automations, title="Someday", due="2026-11-30 09:00")
    _task(store, automations, title="No date")

    digest = review.review_digest(store, now=NOW)
    assert digest["total"] == 3
    projects = {project["id"]: project for project in digest["projects"]}
    buckets = {task["title"]: task["bucket"] for task in projects["navig"]["tasks"]}
    assert buckets == {
        "Reply to the supplier": "overdue",
        "Write to three people": "due",
        "Renew domain": "snoozed",
    }
    assert "overdue" in next(
        task["reason"] for task in projects["navig"]["tasks"]
        if task["title"] == "Reply to the supplier"
    )
    assert overdue["id"] in {task["id"] for task in projects["navig"]["tasks"]}


def test_digest_is_project_scoped(store, automations):
    _task(store, automations, title="NAVIG thing", due="2026-10-20 09:00")
    _task(store, automations, title="Schema thing", project="SCHEMA", due="2026-10-20 09:00")
    digest = review.review_digest(store, project="schema", now=NOW)
    assert digest["total"] == 1
    assert digest["projects"][0]["id"] == "schema"
    assert digest["projects"][0]["tasks"][0]["title"] == "Schema thing"


def test_one_row_per_task_a_tick_and_the_task_itself(store, automations):
    """The old card spent four buttons on every task; the tick and the title are enough.

    Snooze and delegate live on the task's own screen, which the title opens — so the
    review stays a list you can read instead of a grid of twenty buttons.
    """
    task = _task(store, automations, title="Reply to the supplier", due="2026-10-20 09:00")
    sender = Sender()
    result = asyncio.run(
        review.send_review(store, now=NOW, sender=sender, chat="42", config=automations)
    )
    assert result["sent"] is True
    chat, screen, context = sender.calls[0]
    assert chat == "42"
    assert context.key == "review"
    assert "NAVIG" in screen.text()
    rows = [row for row in screen.rows if row]
    assert len(rows) == 1, "one task is one row"
    assert [button.text for button in rows[0]] == ["⏰ Reply to the supplier", "✓ Done"]
    callbacks = [button.callback_data for button in rows[0]]
    key = telegram_cards._task_key(store.get_task(task["id"]))
    assert callbacks == [f"cd:tsk:open:{key}", f"cd:tsk:done:{key}"]


def test_nothing_due_means_no_card(store, automations):
    sender = Sender()
    result = asyncio.run(
        review.send_review(store, now=NOW, sender=sender, chat="42", config=automations)
    )
    assert result["sent"] is False
    assert result["reason"] == "nothing due"
    assert sender.calls == []


def test_the_done_button_completes_the_task(store, automations, bound_store):
    task = _task(store, automations, title="Reply to the supplier", due="2026-10-20 09:00")
    screen = asyncio.run(
        telegram_cards.handle(
            Action(prefix="tsk", action="done", key=_key(store, task), chat_id=1, message_id=2)
        )
    )
    assert screen.title.startswith("✓ Done")
    assert store.get_task(task["id"])["status"] == "done"


def test_the_snooze_button_pushes_it_out_one_day(store, automations, bound_store):
    task = _task(store, automations, title="Reply to the supplier", due="2026-10-20 09:00")
    screen = asyncio.run(
        telegram_cards.handle(
            Action(prefix="tsk", action="snooze", key=_key(store, task), chat_id=1, message_id=2)
        )
    )
    assert screen.title.startswith("Snoozed 1 day")
    row = store.get_task(task["id"])
    assert row["status"] == "snoozed"
    assert row["snooze_until"] is not None


def test_the_delegate_button_assigns_the_agent(store, automations, bound_store):
    task = _task(store, automations, title="Reply to the supplier", due="2026-10-20 09:00")
    asyncio.run(
        telegram_cards.handle(
            Action(prefix="tsk", action="delegate", key=_key(store, task), chat_id=1, message_id=2)
        )
    )
    assert store.get_task(task["id"])["owner"] == "agent"


def test_the_open_button_returns_a_detail_screen(store, automations, bound_store):
    task = _task(store, automations, title="Reply to the supplier", due="2026-10-20 09:00")
    screen = asyncio.run(
        telegram_cards.handle(
            Action(prefix="tsk", action="open", key=task["id"], chat_id=1, message_id=2)
        )
    )
    assert screen.kind == "detail"
    assert "Reply to the supplier" in screen.text()
    assert "Due:" in screen.text()


def test_a_stale_task_key_explains_itself(store, automations, bound_store):
    screen = asyncio.run(
        telegram_cards.handle(
            Action(prefix="tsk", action="done", key="t-missing", chat_id=1, message_id=2)
        )
    )
    assert "gone" in screen.title.lower() or "could not" in screen.title.lower()


def test_recurring_done_reports_the_next_occurrence(store, automations, bound_store):
    task = _task(
        store, automations, title="Weekly review", due="2026-10-14 09:00", recurrence="weekly"
    )
    screen = asyncio.run(
        telegram_cards.handle(
            Action(prefix="tsk", action="done", key=_key(store, task), chat_id=1, message_id=2)
        )
    )
    assert "Next due" in screen.text()
    assert store.get_task(task["id"])["status"] == "open"


def test_snoozed_expiry_is_inside_the_horizon_not_beyond_it(store, automations):
    soon = _task(store, automations, title="Soon", due="2026-11-01 09:00")
    later = _task(store, automations, title="Later", due="2026-11-01 09:00")
    engine.snooze_task(store, soon["id"], duration="3h", now=NOW)
    engine.snooze_task(store, later["id"], duration="3d", now=NOW)
    digest = review.review_digest(store, now=NOW)
    titles = [task["title"] for project in digest["projects"] for task in project["tasks"]]
    assert "Soon" in titles
    assert "Later" not in titles
    assert digest["total"] == 1
    assert digest["generated_at"] == "2026-10-21T12:00:00.000000Z"
