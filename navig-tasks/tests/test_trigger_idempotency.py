"""Two ticks fire once, schedules advance, task-due triggers are project scoped."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from navig_tasks import engine

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


class Sender:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(self, chat_id, screen, context):
        self.calls.append((str(chat_id), screen.title, context.key))
        return {"message_id": len(self.calls)}


# A tiny helper keeps the stored shape identical to the engine's own writes.
def _past(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def test_two_ticks_fire_one_scheduled_trigger(store, automations):
    trigger = engine.add_trigger(
        store, project="NAVIG", kind="cron", schedule="*/5 * * * *",
        config={}, now=NOW, config_root=automations,
    )
    engine.add_action(
        store, trigger=trigger["id"], kind="notify_telegram",
        config={"title": "Ping", "body": "{project_title}"}, now=NOW,
        config_root=automations,
    )
    store.update_trigger(trigger["id"], {"next_run": _past(NOW - timedelta(minutes=1))})
    sender = Sender()

    async def run():
        first = await engine.tick(store, now=NOW, config=automations, sender=sender, chat="1")
        second = await engine.tick(store, now=NOW, config=automations, sender=sender, chat="1")
        return first, second

    import asyncio

    first, second = asyncio.run(run())
    assert first["fired"] == 1
    assert second["fired"] == 0
    assert len(sender.calls) == 1
    fired = [event for event in store.list_events(limit=50) if event["kind"] == "trigger.fired"]
    assert len(fired) == 1


def test_a_claim_is_atomic_across_two_store_connections(store, tmp_path):
    from navig_tasks.store import TasksStore

    other = TasksStore(store.db_path)
    assert store.claim("same-key", _past(NOW)) is True
    assert other.claim("same-key", _past(NOW)) is False


def test_the_next_run_advances_after_a_fire(store, automations):
    trigger = engine.add_trigger(
        store, project="NAVIG", kind="cron", schedule="*/5 * * * *",
        config={}, now=NOW, config_root=automations,
    )
    store.update_trigger(trigger["id"], {"next_run": _past(NOW - timedelta(minutes=1))})
    import asyncio

    asyncio.run(engine.tick(store, now=NOW, config=automations))
    row = store.get_trigger(trigger["id"])
    assert row["next_run"] is not None
    assert row["next_run"] > _past(NOW)
    assert row["last_fired_at"] is not None


def test_a_task_due_trigger_fires_once_per_due_task(store, automations):
    task = engine.add_task(
        store, project="NAVIG", title="Call back", due="2026-10-20 09:00",
        now=NOW, config=automations,
    )
    trigger = engine.add_trigger(
        store, project="NAVIG", kind="task_due", config={}, now=NOW,
        config_root=automations,
    )
    sender = Sender()
    import asyncio

    first = asyncio.run(engine.tick(store, now=NOW, config=automations, sender=sender, chat="1"))
    second = asyncio.run(engine.tick(store, now=NOW, config=automations, sender=sender, chat="1"))
    assert first["fired"] == 1
    assert second["fired"] == 0
    assert len([row for row in store.list_events(limit=50) if row["kind"] == "trigger.fired"]) == 1
    assert trigger["project_id"] == task["project_id"] == "navig"


def test_a_project_filter_only_fires_that_project(store, automations):
    for project in ("NAVIG", "SCHEMA"):
        trigger = engine.add_trigger(
            store, project=project, kind="cron", schedule="*/5 * * * *",
            config={}, now=NOW, config_root=automations,
        )
        engine.add_action(
            store, trigger=trigger["id"], kind="notify_telegram",
            config={"title": project, "body": "{project_title}"}, now=NOW,
            config_root=automations,
        )
        store.update_trigger(trigger["id"], {"next_run": _past(NOW - timedelta(minutes=1))})
    sender = Sender()
    import asyncio

    result = asyncio.run(
        engine.tick(store, now=NOW, project="SCHEMA", config=automations, sender=sender, chat="1")
    )
    assert result["fired"] == 1
    assert [call[1] for call in sender.calls] == ["SCHEMA"]


def test_a_broken_schedule_is_recorded_and_does_not_kill_the_tick(store, automations):
    trigger = engine.add_trigger(
        store, project="NAVIG", kind="cron", schedule="*/5 * * * *",
        config={}, now=NOW, config_root=automations,
    )
    # Corrupt the stored config directly: this is what a torn external edit looks like.
    store._write(
        "UPDATE triggers SET config = '{}' WHERE id = ?", (trigger["id"],)
    )
    store.update_trigger(trigger["id"], {"next_run": _past(NOW - timedelta(minutes=1))})
    import asyncio

    result = asyncio.run(engine.tick(store, now=NOW, config=automations))
    assert result["fired"] == 0
    assert any("no schedule" in event.get("detail", "") for event in store.list_events(limit=20))


def test_dry_run_reports_what_would_fire_without_claiming(store, automations):
    trigger = engine.add_trigger(
        store, project="NAVIG", kind="cron", schedule="*/5 * * * *",
        config={}, now=NOW, config_root=automations,
    )
    store.update_trigger(trigger["id"], {"next_run": _past(NOW - timedelta(minutes=1))})
    import asyncio

    result = asyncio.run(engine.tick(store, now=NOW, config=automations, dry_run=True))
    assert result["would_fire"]
    assert store.get_trigger(trigger["id"])["next_run"] == _past(NOW - timedelta(minutes=1))
    assert not store.has_claim(f"sched:{trigger['id']}:{_past(NOW - timedelta(minutes=1))}")
