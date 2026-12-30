"""Deck routes — the HTTP contract the OS app and the mail bridge use, without a server."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from navig_tasks import deck_routes, engine

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


class FakeRequest:
    def __init__(self, *, query=None, match_info=None, body=None, headers=None):
        self.query = query or {}
        self.match_info = match_info or {}
        self.headers = headers or {}
        self._body = body

    async def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


def _payload(response) -> dict:
    return json.loads(response.body)


def test_overview_answers_the_deck_envelope(bound_store):
    response = asyncio_run(deck_routes.handle_overview(FakeRequest()))
    payload = _payload(response)
    assert response.status == 200
    assert payload["ok"] is True
    assert "tasks" in payload["data"]


def test_projects_and_tasks_are_project_scoped(bound_store):
    created = asyncio_run(
        deck_routes.handle_project_create(FakeRequest(body={"title": "NAVIG"}))
    )
    assert created.status == 201
    response = asyncio_run(
        deck_routes.handle_task_create(
            FakeRequest(
                body={
                    "project": "NAVIG",
                    "title": "Reply to the supplier",
                    "due": "2026-10-22 09:00",
                    "priority": "high",
                }
            )
        )
    )
    assert response.status == 201
    task = _payload(response)["data"]["task"]
    assert task["project_id"] == "navig"
    listed = asyncio_run(deck_routes.handle_tasks(FakeRequest(query={"project": "NAVIG"})))
    assert [row["id"] for row in _payload(listed)["data"]["tasks"]] == [task["id"]]


def test_completing_over_http(bound_store):
    task = engine.add_task(
        bound_store, project="NAVIG", title="One", due="2026-10-20 09:00", now=NOW
    )
    response = asyncio_run(
        deck_routes.handle_task_done(FakeRequest(match_info={"id": task["id"]}))
    )
    assert _payload(response)["data"]["task"]["status"] == "done"


def test_review_get_and_post(bound_store, automations):
    engine.add_task(
        bound_store, project="NAVIG", title="Overdue", due="2026-10-20 09:00",
        now=NOW, config=automations,
    )
    digest = asyncio_run(deck_routes.handle_review_get(FakeRequest(query={"limit": "5"})))
    assert _payload(digest)["data"]["total"] == 1
    sent = asyncio_run(
        deck_routes.handle_review_post(
            FakeRequest(body={"dry_run": True, "limit": 5})
        )
    )
    data = _payload(sent)["data"]
    assert data["dry_run"] is True
    assert data["card_text"]


def test_approvals_never_expose_the_raw_snapshot(bound_store, automations):
    trigger = engine.add_trigger(
        bound_store, project="NAVIG", kind="cron", schedule="*/5 * * * *",
        config={}, now=NOW, config_root=automations,
    )
    engine.add_action(
        bound_store, trigger=trigger["id"], kind="shell", config={"command": "echo hello"},
        now=NOW, config_root=automations,
    )
    from navig_tasks import actions as A

    approval = A.create_approval(
        bound_store, bound_store.list_actions(trigger_id=trigger["id"])[0], trigger, {}
    )
    response = asyncio_run(deck_routes.handle_approvals(FakeRequest(query={"status": "pending"})))
    rows = _payload(response)["data"]["approvals"]
    assert rows[0]["id"] == approval["id"]
    assert "payload" not in rows[0]
    assert rows[0]["config_preview"]["command"] == "echo hello"


def test_webhook_requires_the_configured_secret(bound_store, automations):
    trigger = engine.add_trigger(
        bound_store, project="NAVIG", kind="webhook", config={"secret": "s3cret"},
        now=NOW, config_root=automations,
    )
    denied = asyncio_run(
        deck_routes.handle_webhook(
            FakeRequest(match_info={"id": trigger["id"]}, body={"id": "evt-1"})
        )
    )
    assert denied.status == 403
    allowed = asyncio_run(
        deck_routes.handle_webhook(
            FakeRequest(
                match_info={"id": trigger["id"]},
                body={"id": "evt-1"},
                headers={"X-Tasks-Secret": "s3cret"},
            )
        )
    )
    assert _payload(allowed)["data"]["fired"] is True
    replay = asyncio_run(
        deck_routes.handle_webhook(
            FakeRequest(
                match_info={"id": trigger["id"]},
                body={"id": "evt-1"},
                headers={"X-Tasks-Secret": "s3cret"},
            )
        )
    )
    assert _payload(replay)["data"]["fired"] is False


def test_the_event_bridge_accepts_a_watch_batch(bound_store, automations):
    engine.add_trigger(
        bound_store, project="NAVIG", kind="email",
        config={"matcher": {"label": "Important"}}, now=NOW, config_root=automations,
    )
    response = asyncio_run(
        deck_routes.handle_event(
            FakeRequest(
                body={
                    "kind": "email",
                    "messages": [
                        {
                            "id": "msg-1",
                            "from": "supplier@example.test",
                            "subject": "Hello",
                            "labels": ["Important"],
                        }
                    ],
                }
            )
        )
    )
    data = _payload(response)["data"]
    assert data["messages"] == 1
    assert data["fired"] == 1


def test_a_trigger_can_be_disabled_and_removed_over_http(bound_store, automations):
    trigger = engine.add_trigger(
        bound_store, project="NAVIG", kind="cron", schedule="*/5 * * * *",
        config={}, now=NOW, config_root=automations,
    )
    engine.add_action(
        bound_store, trigger=trigger["id"], kind="notify_telegram",
        config={"title": "Ping"}, now=NOW, config_root=automations,
    )
    disabled = asyncio_run(
        deck_routes.handle_trigger_update(
            FakeRequest(match_info={"id": trigger["id"]}, body={"enabled": False})
        )
    )
    row = _payload(disabled)["data"]["trigger"]
    assert row["enabled"] is False and len(row["actions"]) == 1
    assert bound_store.get_trigger(trigger["id"])["enabled"] is False

    enabled = asyncio_run(
        deck_routes.handle_trigger_update(
            FakeRequest(match_info={"id": trigger["id"]}, body={"enabled": True})
        )
    )
    assert _payload(enabled)["data"]["trigger"]["enabled"] is True

    removed = asyncio_run(
        deck_routes.handle_trigger_delete(FakeRequest(match_info={"id": trigger["id"]}))
    )
    assert _payload(removed)["data"]["removed"] is True
    assert bound_store.get_trigger(trigger["id"]) is None
    assert bound_store.list_actions(trigger_id=trigger["id"]) == []


def test_the_route_table_is_pinned():
    table = deck_routes.routes_snapshot()
    assert len(table) == 37
    assert all(entry["path"].startswith("/api/deck/tasks") for entry in table)
    assert {"method": "POST", "path": "/api/deck/tasks/hooks/{id}"} in table
    assert {"method": "PATCH", "path": "/api/deck/tasks/triggers/{id}"} in table
    assert {"method": "DELETE", "path": "/api/deck/tasks/triggers/{id}"} in table
    assert {"method": "GET", "path": "/api/deck/tasks/campaigns"} in table
    assert {"method": "POST", "path": "/api/deck/tasks/campaigns/{id}/advance"} in table
    assert {"method": "POST", "path": "/api/deck/tasks/campaigns/{id}/verify"} in table


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)
