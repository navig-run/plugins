"""Task lifecycle, recurrence, snooze, delegate and project scoping."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from navig_tasks import config as C
from navig_tasks import engine
from navig_tasks.timeutil import iso, parse_iso, parse_when

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


def _add(store, automations, **kwargs):
    params = {
        "project": "NAVIG",
        "title": "Reply to the supplier",
        "due": "2026-10-20 09:00",
        "now": NOW,
        "config": automations,
    }
    params.update(kwargs)
    return engine.add_task(store, **params)


def test_add_is_project_scoped_and_parses_a_local_due_time(store, automations):
    task = _add(store, automations)
    assert task["project_id"] == "navig"
    assert task["status"] == "open"
    assert task["priority"] == 2
    # 09:00 local → stored UTC; compare in UTC, never against a literal offset.
    assert parse_iso(task["due_at"]) == parse_iso(iso(parse_when("2026-10-20 09:00", now=NOW)))


def test_projects_come_from_config_and_are_created_idempotently(store, automations):
    engine.sync_projects(store, config=automations)
    engine.sync_projects(store, config=automations)
    rows = {row["id"]: row["title"] for row in store.list_projects()}
    assert rows == {"navig": "NAVIG", "schema": "Schema"}


def test_completing_a_once_task_closes_it(store, automations):
    task = _add(store, automations)
    done = engine.complete_task(store, task["id"], now=NOW)
    assert done["status"] == "done"
    assert done["recurred"] is False
    assert done["done_at"] is not None


def test_a_recurring_task_reopens_at_its_next_future_occurrence(store, automations):
    task = _add(store, automations, due="2026-10-19 09:00", recurrence="daily")
    done = engine.complete_task(store, task["id"], now=NOW)
    assert done["status"] == "open"
    assert done["recurred"] is True
    next_due = parse_iso(done["next_due"])
    assert next_due is not None and next_due > NOW
    # The catch-up loop skips every missed occurrence; the next one is tomorrow.
    assert next_due.date() >= NOW.date()


def test_a_second_done_press_does_not_skip_a_cycle(store, automations):
    task = _add(store, automations, due="2026-10-21 08:00", recurrence="daily")
    first = engine.complete_task(store, task["id"], now=NOW)
    assert first["recurred"] is True
    next_due = first["next_due"]
    second = engine.complete_task(store, task["id"], now=NOW)
    assert second["already_done"] is True
    assert second["due_at"] == next_due


def test_every_n_days_recurrence(store, automations):
    task = _add(store, automations, due="2026-10-01 09:00", recurrence="every-3-days")
    done = engine.complete_task(store, task["id"], now=NOW)
    assert done["recurred"] is True
    next_due = parse_iso(done["next_due"])
    assert next_due is not None and next_due > NOW
    assert (next_due.date() - NOW.date()).days in (0, 1, 2, 3)


def test_snooze_moves_it_out_then_tick_wakes_it(store, automations):
    task = _add(store, automations)
    snoozed = engine.snooze_task(store, task["id"], duration="2h", now=NOW)
    assert snoozed["status"] == "snoozed"
    assert engine.wake_snoozed(store, now=NOW) == []
    woken = engine.wake_snoozed(store, now=NOW + timedelta(hours=3))
    assert [row["id"] for row in woken] == [task["id"]]
    assert store.get_task(task["id"])["status"] == "open"


def test_delegate_assigns_the_agent_and_keeps_it_open(store, automations):
    task = _add(store, automations)
    delegated = engine.delegate_task(store, task["id"], note="draft the reply", now=NOW)
    assert delegated["owner"] == "agent"
    assert delegated["status"] == "open"
    assert "draft the reply" in delegated["notes"]


def test_cancel_is_terminal(store, automations):
    task = _add(store, automations)
    cancelled = engine.cancel_task(store, task["id"], reason="not needed", now=NOW)
    assert cancelled["status"] == "cancelled"
    with pytest.raises(engine.TasksError):
        engine.snooze_task(store, task["id"], now=NOW)


def test_listing_filters_by_project_and_status(store, automations):
    _add(store, automations, title="NAVIG one")
    _add(store, automations, title="Schema one", project="SCHEMA")
    navig = store.list_tasks(project_id="navig", status="open")
    schema = store.list_tasks(project_id="schema", status="open")
    assert [row["title"] for row in navig] == ["NAVIG one"]
    assert [row["title"] for row in schema] == ["Schema one"]


def test_an_unknown_recurrence_is_refused(store, automations):
    with pytest.raises(engine.TasksError):
        _add(store, automations, recurrence="every blue moon")


def test_a_torn_json_column_reads_as_its_empty_shape(store, automations):
    task = _add(store, automations)
    store._write("UPDATE tasks SET tags = '{not json' WHERE id = ?", (task["id"],))
    assert store.get_task(task["id"])["tags"] == []


def test_config_failure_falls_back_to_defaults(monkeypatch):
    import navig.config as config_mod

    def _boom():
        raise RuntimeError("config unreadable")

    monkeypatch.setattr(config_mod, "get_config_manager", _boom)
    assert C.review()["time"] == "08:30"
    assert C.shell()["dry_run"] is True
    assert C.router_alias() == "navig/smart"


def test_parse_when_accepts_the_documented_forms():
    assert parse_when("in 3 days", now=NOW) == NOW + timedelta(days=3)
    assert parse_when("2h", now=NOW) == NOW + timedelta(hours=2)
    assert parse_when("tomorrow 09:00", now=NOW) is not None
    assert parse_when("2026-10-25", now=NOW) is not None
    assert parse_when("", now=NOW) is None
    with pytest.raises(ValueError):
        parse_when("next fortnight", now=NOW)
