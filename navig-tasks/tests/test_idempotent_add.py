"""A replayed add is the same task — never a second one.

Incident 2026-10-22: the 06:19 cabinet import replayed three tasks that already existed
(same title, same due) and the review card presented both rows. `engine.add_task` now
reuses an open row whose project, normalised title and resolved due moment match, so an
import/cabinet replay is idempotent. Genuinely different tasks (title or due differ) are
still created.
"""

from __future__ import annotations

from navig_tasks import engine


def _add(store, **overrides):
    fields = {
        "project": "NAVIG",
        "title": "Reply to the supplier (Telegram 1000001) - send GAZE invite",
        "due": "2030-01-02T21:59:00Z",
    }
    fields.update(overrides)
    return engine.add_task(store, **fields)


def test_the_same_task_added_twice_reuses_the_open_row(store):
    first = _add(store)
    second = _add(store)

    assert first["id"] == second["id"]
    rows = store.list_tasks(project_id=first["project_id"])
    assert len(rows) == 1


def test_a_case_difference_is_the_same_task(store):
    first = _add(store)
    second = _add(store, title="reply to the supplier (telegram 1000001) - send gaze invite")

    assert first["id"] == second["id"]
    assert len(store.list_tasks(project_id=first["project_id"])) == 1


def test_a_different_due_is_a_new_task(store):
    first = _add(store)
    second = _add(store, due="2030-01-03T21:59:00Z")

    assert first["id"] != second["id"]
    assert len(store.list_tasks(project_id=first["project_id"])) == 2


def test_a_different_title_is_a_new_task(store):
    first = _add(store)
    second = _add(store, title="Reply to Jordan - send GAZE invite")

    assert first["id"] != second["id"]
    assert len(store.list_tasks(project_id=first["project_id"])) == 2


def test_a_completed_task_does_not_block_re_adding_it(store):
    import datetime

    first = _add(store)
    engine.complete_task(store, first["id"], now=datetime.datetime.now(datetime.timezone.utc))
    second = _add(store)

    assert second["id"] != first["id"]
    assert len(store.list_tasks(project_id=first["project_id"], include_done=True)) == 2
