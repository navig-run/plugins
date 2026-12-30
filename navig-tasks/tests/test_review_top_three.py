"""The review card: three named tasks, versioned buttons, and the page stays put."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from navig.telegram.cards import Action, Context, render

from navig_tasks import engine, review
from navig_tasks import telegram_cards as TC

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


def _seed(store, automations, count=5):
    return [
        engine.add_task(store, project="NAVIG", title=f"Task number {n}",
                        due=f"2026-10-{10 + n:02d} 09:00", now=NOW, config=automations)
        for n in range(1, count + 1)
    ]


def _card(store, **kw):
    return TC.review_screen(review.review_digest(store, now=NOW), now=NOW, **kw)


def _buttons(screen):
    _text, rows = render(screen, Context(TC.PREFIX, "review"))
    return [b for row in rows for b in row]


def _press(action, key):
    return asyncio.run(TC.handle(Action(prefix="tsk", action=action, key=key,
                                        chat_id=1, message_id=2)))


def _data(screen, text_part):
    data = next(b["callback_data"] for b in _buttons(screen) if text_part in b["text"])
    return data.split(":", 3)[2:]


def test_three_named_tasks_with_due_project_and_the_remainder(store, automations, bound_store):
    _seed(store, automations)
    screen = _card(store)
    named = [b["text"] for b in _buttons(screen) if "Task number" in b["text"]]
    assert named == ["⏰ Task number 1", "⏰ Task number 2", "⏰ Task number 3"]
    assert not any(b["text"].strip().endswith(("✓ 1", "⏰ 1")) for b in _buttons(screen))
    assert "📁 NAVIG" in screen.body and "due 11 Oct" in screen.body
    assert "2 more" in screen.body
    labels = [b["text"] for b in _buttons(screen)]
    assert "📂 Open all" in labels and "Refresh" in labels and "1 / 2" in labels
    everything = _press("all", "review")
    assert all(f"Task number {n}" in everything.body for n in range(1, 6))


def test_callbacks_carry_the_task_id_and_version(store, automations, bound_store):
    tasks = _seed(store, automations, 1)
    screen = _card(store)
    action, key = _data(screen, "Task number 1")
    assert action == "open" and key.split("~")[0] == tasks[0]["id"] and len(key.split("~")) == 3
    menu = _press(action, key)
    labels = [b["text"] for b in _buttons(menu)]
    assert labels[:3] == ["✓ Complete", "⏰ Snooze 1d", "Details"]
    assert "Delegate to agent" in [b["text"] for b in _buttons(_press(*_data(menu, "Details")))]


def test_a_stale_button_changes_nothing(store, automations, bound_store):
    task = _seed(store, automations, 1)[0]
    action, key = _data(_card(store), "✓ Done")
    engine.update_task(store, task["id"], title="Renamed since", now=NOW)
    screen = _press(action, key)
    assert store.get_task(task["id"])["status"] == "open"
    assert "changed" in screen.title.lower() and "Renamed since" in screen.text()


def test_an_old_unversioned_button_asks_again_instead_of_acting(store, automations, bound_store):
    task = _seed(store, automations, 1)[0]
    for action in ("done", "snooze", "delegate"):
        screen = _press(action, task["id"])
        assert "older card" in screen.title.lower()
    row = store.get_task(task["id"])
    assert row["status"] == "open" and row["owner"] != "agent"
    assert _press("page", "7").title.startswith("📋")


def test_completing_on_page_two_stays_on_page_two(store, automations, bound_store):
    _seed(store, automations, 7)
    second = _card(store, page=1)
    screen = _press(*_data(second, "✓ Done"))
    assert screen.title.startswith("✓ Done") and "2/2" in screen.title
    assert "Task number 5" in screen.body and "Task number 1" not in screen.body
