"""Newsletter digest with a fake mail source and a fake NAVIG router — no network."""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from navig_tasks import email_digest, engine

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)

BRIEF = """## Flash news
- A model shipped a new tool.
- A conference opened registration.

## Links
- https://example.test/story — the launch write-up
- https://example.test/conf — registration page

## Action items
- [ ] Read the launch write-up
"""


class Router:
    def __init__(self, text: str = BRIEF, error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.calls: list[dict] = []

    async def complete(self, body, *, model=None, client=""):
        self.calls.append({"body": body, "model": model, "client": client})
        if self.error is not None:
            raise self.error
        return {"choices": [{"message": {"content": self.text}}]}


class Sender:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object, object]] = []

    async def __call__(self, chat_id, screen, context):
        self.calls.append((str(chat_id), screen, context))
        return {"message_id": 5}


def _messages():
    return [
        {
            "id": "m1",
            "from": "news@example.test",
            "subject": "Weekly AI",
            "snippet": "A model shipped a new tool.",
            "body": "Long body about the launch.",
            "labels": ["News"],
            "url": "https://example.test/story",
        },
        {
            "id": "m2",
            "from": "events@example.test",
            "subject": "Conference",
            "snippet": "Registration opened.",
            "labels": ["News"],
            "url": "https://example.test/conf",
        },
    ]


async def _source(query, limit):
    assert "label:\"News\"" in query
    assert limit == 5
    return _messages()


def _trigger(store, automations, **config):
    node = {"matcher": {"label": "News"}, "max_items": 5}
    node.update(config)
    return engine.add_trigger(
        store, project="NAVIG", kind="email_digest", schedule="0 9 * * *",
        config=node, now=NOW, config_root=automations,
    )


def test_digest_collects_summarises_saves_and_cards(store, automations):
    trigger = _trigger(store, automations)
    router = Router()
    sender = Sender()
    result = asyncio.run(
        email_digest.run(
            trigger, project_title="NAVIG", now=NOW, config=automations,
            sender=sender, chat="1", email_source=_source, router=router,
        )
    )
    assert result["status"] == "ok"
    assert result["items"] == 2
    assert result["sent"] is True
    path = Path(result["path"])
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    assert "## Flash news" in text
    assert "## Links" in text
    assert "## Action items" in text
    assert "https://example.test/story" in text
    assert router.calls[0]["model"] == "navig/smart"
    assert router.calls[0]["client"] == "navig-tasks"
    assert "https://example.test/story" in sender.calls[0][1].text()


def test_the_digest_never_touches_an_email_sender(store, automations, monkeypatch):
    class ExplodingOutbox:
        @staticmethod
        def create(**_kwargs):
            raise AssertionError("the digest must never create/send mail")

    fake = SimpleNamespace(outbox=ExplodingOutbox(), gmail=SimpleNamespace())
    monkeypatch.setitem(sys.modules, "navig_email", fake)
    trigger = _trigger(store, automations)
    result = asyncio.run(
        email_digest.run(
            trigger, project_title="NAVIG", now=NOW, config=automations,
            sender=Sender(), chat="1", email_source=_source, router=Router(),
        )
    )
    assert result["status"] == "ok"


def test_a_dry_run_spends_no_model_call_and_writes_no_brief(store, automations):
    trigger = _trigger(store, automations)
    router = Router(error=AssertionError("the router must not be called on a dry run"))
    result = asyncio.run(
        email_digest.run(
            trigger, project_title="NAVIG", now=NOW, config=automations,
            sender=Sender(), chat="1", email_source=_source, router=router, dry_run=True,
        )
    )
    assert result["status"] == "dry_run"
    assert result["items"] == 2
    assert result["path"] == ""
    assert result["sent"] is False
    assert router.calls == []
    assert "## Flash news" in result["brief"]


def test_router_unavailable_degrades_to_a_labelled_raw_digest(store, automations):
    trigger = _trigger(store, automations)
    result = asyncio.run(
        email_digest.run(
            trigger, project_title="NAVIG", now=NOW, config=automations,
            sender=Sender(), chat="1", email_source=_source,
            router=Router(error=RuntimeError("no route to model")),
        )
    )
    assert result["status"] == "degraded"
    assert "Model summary unavailable" in result["brief"]
    assert "no route to model" in result["brief"]
    assert Path(result["path"]).exists()


def test_email_unavailable_is_reported_not_invented(store, automations):
    trigger = _trigger(store, automations)

    async def broken(_query, _limit):
        raise RuntimeError("mailbox disconnected")

    result = asyncio.run(
        email_digest.run(
            trigger, project_title="NAVIG", now=NOW, config=automations,
            sender=Sender(), chat="1", email_source=broken, router=Router(),
        )
    )
    assert result["status"] == "unavailable"
    assert "mailbox disconnected" in result["reason"]
    assert result["path"] == ""
    assert result["sent"] is False


def test_no_matching_mail_is_empty_and_sends_nothing(store, automations):
    trigger = _trigger(store, automations)

    async def empty(_query, _limit):
        return []

    sender = Sender()
    result = asyncio.run(
        email_digest.run(
            trigger, project_title="NAVIG", now=NOW, config=automations,
            sender=sender, chat="1", email_source=empty, router=Router(),
        )
    )
    assert result["status"] == "empty"
    assert result["sent"] is False
    assert sender.calls == []


def test_a_due_digest_trigger_fires_once_through_tick(store, automations):
    trigger = _trigger(store, automations)
    store.update_trigger(
        trigger["id"], {"next_run": NOW.replace(minute=0).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    )
    sender = Sender()
    router = Router()
    import asyncio as _asyncio

    first = _asyncio.run(
        engine.tick(
            store, now=NOW, config=automations, sender=sender, chat="1",
            email_source=_source, router=router,
        )
    )
    second = _asyncio.run(
        engine.tick(
            store, now=NOW, config=automations, sender=sender, chat="1",
            email_source=_source, router=router,
        )
    )
    assert first["digests"][0]["status"] == "ok"
    assert second["fired"] == 0
    assert len(sender.calls) == 1  # one digest card, not one per tick


def test_an_alias_in_the_trigger_config_wins(store, automations):
    trigger = _trigger(store, automations, alias="navig/fast")
    router = Router()
    asyncio.run(
        email_digest.run(
            trigger, project_title="NAVIG", now=NOW, config=automations,
            sender=Sender(), chat="1", email_source=_source, router=router,
        )
    )
    assert router.calls[0]["model"] == "navig/fast"
