"""Review card campaign section, in-chat campaign buttons and the deck routes."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

from navig.telegram.cards import Action

from navig_tasks import actions as A
from navig_tasks import campaign as CP
from navig_tasks import deck_routes, engine, review, telegram_cards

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


def _run(coro):
    return asyncio.run(coro)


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


def test_the_digest_carries_campaign_phase_and_progress(store, tmp_path, automations):
    row = _campaign(store, tmp_path)
    done = engine.add_task(
        store, project="NAVIG", title="Build it", due="2026-10-20 09:00",
        campaign=row["id"], now=NOW, config=automations,
    )
    engine.complete_task(store, done["id"], now=NOW)
    due = engine.add_task(
        store, project="NAVIG", title="Ship it", due="2026-10-20 09:00",
        campaign=row["id"], phase="ship", now=NOW, config=automations,
    )
    digest = review.review_digest(store, now=NOW, config=automations)
    project = digest["projects"][0]
    assert [task["id"] for task in project["tasks"]] == [due["id"]]
    brief = project["tasks"][0]["campaign"]
    assert brief["id"] == row["id"]
    assert brief["phase"] == "build"
    assert brief["current"]["done"] == 1 and brief["current"]["total"] == 1
    assert brief["can_advance"] is True, "the build phase is complete"
    assert [campaign["id"] for campaign in project["campaigns"]] == [row["id"]]
    assert "Campaign status" in review.review_text(digest)
    assert "Ship v1 / build" in review.review_text(digest)


def test_the_review_card_adds_open_advance_and_pause_per_campaign(store, tmp_path, automations):
    row = _campaign(store, tmp_path)
    done = engine.add_task(
        store, project="NAVIG", title="Build it", due="2026-10-20 09:00",
        campaign=row["id"], now=NOW, config=automations,
    )
    engine.complete_task(store, done["id"], now=NOW)
    engine.add_task(
        store, project="NAVIG", title="Ship it", due="2026-10-20 09:00",
        campaign=row["id"], phase="ship", now=NOW, config=automations,
    )
    digest = review.review_digest(store, now=NOW, config=automations)
    screen = telegram_cards.review_screen(digest, now=NOW)
    rows = [row_ for row_ in screen.rows if row_]
    labels = [[button.text for button in row_] for row_ in rows]
    assert labels[0] == ["⏰ Ship it", "✓ Done"], "one row per task, named"
    assert "⏰ Ship it" in screen.text()
    assert labels[1] == ["Open campaign", "Advance phase", "Pause"], "the campaign's own controls follow it"
    callbacks = [button.callback_data for button in rows[1]]
    assert callbacks == [
        f"cd:tsk:campaign:{row['id']}",
        f"cd:tsk:advance:{row['id']}",
        f"cd:tsk:pause:{row['id']}",
    ]


def test_advance_is_not_offered_while_the_phase_has_work(store, tmp_path, automations):
    row = _campaign(store, tmp_path)
    engine.add_task(
        store, project="NAVIG", title="Still building", due="2026-10-20 09:00",
        campaign=row["id"], now=NOW, config=automations,
    )
    digest = review.review_digest(store, now=NOW, config=automations)
    screen = telegram_cards.review_screen(digest, now=NOW)
    labels = [button.text for row_ in screen.rows for button in row_]
    assert "Advance phase" not in labels
    assert "Open campaign" in labels and "Pause" in labels


def test_a_paused_campaign_offers_open_but_not_pause(store, tmp_path, automations):
    row = _campaign(store, tmp_path)
    engine.add_task(
        store, project="NAVIG", title="Waiting", due="2026-10-20 09:00",
        campaign=row["id"], now=NOW, config=automations,
    )
    CP.pause_campaign(store, row["id"], now=NOW)
    digest = review.review_digest(store, now=NOW, config=automations)
    screen = telegram_cards.review_screen(digest, now=NOW)
    labels = [button.text for row_ in screen.rows for button in row_]
    assert "Open campaign" in labels
    assert "Pause" not in labels
    assert "Advance phase" not in labels


def test_the_campaign_button_opens_a_detail_screen(store, tmp_path, automations, bound_store):
    row = _campaign(store, tmp_path)
    engine.add_task(
        store, project="NAVIG", title="Build it", due="2026-10-20 09:00",
        campaign=row["id"], now=NOW, config=automations,
    )
    screen = _run(
        telegram_cards.handle(
            Action(prefix="tsk", action="campaign", key=row["id"], chat_id=1, message_id=2)
        )
    )
    assert screen.kind == "detail"
    assert "Ship v1" in screen.text()
    assert "Phase: build" in screen.text()
    texts = [button.text for row_ in screen.rows for button in row_]
    assert "Open campaign" in texts
    assert "Pause" in texts


def test_the_advance_button_advances_when_permitted(store, tmp_path, automations, bound_store):
    row = _campaign(store, tmp_path)
    done = engine.add_task(
        store, project="NAVIG", title="Build it", campaign=row["id"], now=NOW,
        config=automations,
    )
    engine.complete_task(store, done["id"], now=NOW)
    screen = _run(
        telegram_cards.handle(
            Action(prefix="tsk", action="advance", key=row["id"], chat_id=1, message_id=2)
        )
    )
    assert "Advanced to ship" in screen.title
    assert store.get_campaign(row["id"])["phase"] == "ship"


def test_the_advance_button_explains_a_refusal(store, tmp_path, automations, bound_store):
    row = _campaign(store, tmp_path)
    engine.add_task(
        store, project="NAVIG", title="Unfinished", campaign=row["id"], now=NOW,
        config=automations,
    )
    screen = _run(
        telegram_cards.handle(
            Action(prefix="tsk", action="advance", key=row["id"], chat_id=1, message_id=2)
        )
    )
    assert screen.title == "Campaign refused"
    assert "task(s) left" in screen.text()
    assert store.get_campaign(row["id"])["phase"] == "build"


def test_the_pause_button_pauses(store, tmp_path, bound_store):
    row = _campaign(store, tmp_path)
    screen = _run(
        telegram_cards.handle(
            Action(prefix="tsk", action="pause", key=row["id"], chat_id=1, message_id=2)
        )
    )
    assert screen.title == "Campaign paused"
    assert store.get_campaign(row["id"])["state"] == "paused"


# ── deck ────────────────────────────────────────────────────────────────────


def test_deck_campaign_crud_and_task_attachment(bound_store, tmp_path, automations):
    created = _run(
        deck_routes.handle_campaign_create(
            FakeRequest(
                body={
                    "project": "NAVIG",
                    "title": "Ship v1",
                    "goal": "Ship it",
                    "phases": "build,ship",
                    "tokens": 500,
                    "start": True,
                }
            )
        )
    )
    assert created.status == 201
    campaign = _payload(created)["data"]["campaign"]
    assert campaign["state"] == "active"

    listed = _run(deck_routes.handle_campaigns(FakeRequest(query={"project": "NAVIG"})))
    assert [row["id"] for row in _payload(listed)["data"]["campaigns"]] == [campaign["id"]]

    task_response = _run(
        deck_routes.handle_task_create(
            FakeRequest(
                body={
                    "project": "NAVIG",
                    "title": "Build it",
                    "campaign": campaign["id"],
                    "phase": "build",
                }
            )
        )
    )
    task = _payload(task_response)["data"]["task"]
    assert task["campaign_id"] == campaign["id"] and task["phase"] == "build"

    filtered = _run(
        deck_routes.handle_tasks(
            FakeRequest(query={"campaign": campaign["id"], "phase": "build"})
        )
    )
    assert [row["id"] for row in _payload(filtered)["data"]["tasks"]] == [task["id"]]

    shown = _run(
        deck_routes.handle_campaign_get(
            FakeRequest(match_info={"id": campaign["id"]})
        )
    )
    data = _payload(shown)["data"]
    assert data["progress"]["overall"]["total"] == 1
    assert data["campaign"]["title"] == "Ship v1"


def test_deck_checkpoint_verify_advance_pause_resume_and_done(bound_store, tmp_path):
    import sys

    created = _run(
        deck_routes.handle_campaign_create(
            FakeRequest(
                body={
                    "project": "NAVIG",
                    "title": "Ship v1",
                    "phases": "build,ship",
                    "verify": f'"{sys.executable}" -c "import sys; sys.exit(0)"',
                    "start": True,
                }
            )
        )
    )
    campaign = _payload(created)["data"]["campaign"]
    task = engine.add_task(
        bound_store, project="NAVIG", title="Build it", campaign=campaign["id"], now=NOW
    )
    checkpoint = _run(
        deck_routes.handle_campaign_checkpoint(
            FakeRequest(
                match_info={"id": campaign["id"]},
                body={"status": "in_progress", "done": ["build"], "next": ["ship"]},
            )
        )
    )
    assert _payload(checkpoint)["data"]["checkpoint"]["round"] == 1

    verified = _run(
        deck_routes.handle_campaign_verify(
            FakeRequest(match_info={"id": campaign["id"]}, body={})
        )
    )
    assert _payload(verified)["data"]["verify"]["ok"] is True

    engine.complete_task(bound_store, task["id"], now=NOW)
    advanced = _run(
        deck_routes.handle_campaign_advance(
            FakeRequest(match_info={"id": campaign["id"]}, body={})
        )
    )
    assert _payload(advanced)["data"]["to"] == "ship"

    paused = _run(
        deck_routes.handle_campaign_pause(FakeRequest(match_info={"id": campaign["id"]}))
    )
    assert _payload(paused)["data"]["campaign"]["state"] == "paused"
    resumed = _run(
        deck_routes.handle_campaign_resume(
            FakeRequest(match_info={"id": campaign["id"]}, body={})
        )
    )
    assert _payload(resumed)["data"]["campaign"]["state"] == "active"

    done = _run(
        deck_routes.handle_campaign_done(
            FakeRequest(match_info={"id": campaign["id"]}, body={})
        )
    )
    assert _payload(done)["data"]["campaign"]["state"] == "done"


def test_deck_advance_refusal_uses_the_error_envelope(bound_store, tmp_path):
    created = _run(
        deck_routes.handle_campaign_create(
            FakeRequest(
                body={"project": "NAVIG", "title": "Ship v1", "start": True}
            )
        )
    )
    campaign = _payload(created)["data"]["campaign"]
    engine.add_task(
        bound_store, project="NAVIG", title="Unfinished", campaign=campaign["id"], now=NOW
    )
    response = _run(
        deck_routes.handle_campaign_advance(
            FakeRequest(match_info={"id": campaign["id"]}, body={})
        )
    )
    payload = _payload(response)
    assert response.status == 422
    assert payload["ok"] is False
    assert payload["code"] == "validation_failed"
    assert "task(s) left" in payload["error"]


def test_deck_task_update_can_attach_and_clear_a_campaign(bound_store, tmp_path):
    campaign = _campaign(bound_store, tmp_path, phases="only", start=True)
    task = engine.add_task(bound_store, project="NAVIG", title="One", now=NOW)
    attached = _run(
        deck_routes.handle_task_update(
            FakeRequest(
                match_info={"id": task["id"]},
                body={"campaign": campaign["id"], "phase": "only"},
            )
        )
    )
    row = _payload(attached)["data"]["task"]
    assert row["campaign_id"] == campaign["id"] and row["phase"] == "only"
    cleared = _run(
        deck_routes.handle_task_update(
            FakeRequest(match_info={"id": task["id"]}, body={"campaign": ""})
        )
    )
    row = _payload(cleared)["data"]["task"]
    assert row["campaign_id"] is None and row["phase"] is None


def test_budget_refusal_is_visible_in_the_deck_task_list(bound_store, tmp_path):
    campaign = _campaign(bound_store, tmp_path, tokens=1, start=True)
    task = engine.add_task(
        bound_store, project="NAVIG", title="Run", campaign=campaign["id"], now=NOW
    )
    bound_store.update_campaign(campaign["id"], {"used": {"tokens": 1, "failures": 0}})
    refusal = _run(
        A.execute_action(
            {"id": "a", "kind": "agent_run", "config": {"prompt": "go"}},
            {"campaign_id": campaign["id"], "task": task["id"]},
            store=bound_store,
            agent_runner=lambda plan: {"ok": True},
            now=NOW,
        )
    )
    assert refusal["blocker"] == "budget-token"
    shown = _run(
        deck_routes.handle_campaign_get(
            FakeRequest(match_info={"id": campaign["id"]})
        )
    )
    data = _payload(shown)["data"]
    assert data["campaign"]["terminal"] == "budget"
    assert any(row["kind"] == "campaign.budget_refused" for row in data["events"])
