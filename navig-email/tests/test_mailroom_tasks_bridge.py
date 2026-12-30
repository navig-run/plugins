"""The mail watch → navig-tasks bridge.

What this pins:

* every message in one watch pass is handed over **once**, in the engine's event
  shape (no attachments, no headers, no recipients);
* a trigger fires once even when the same mail is delivered twice (the engine's
  durable claim is the idempotency boundary);
* a missing navig-tasks cannot fail a mail pass, and the default path touches no
  network;
* malformed messages are dropped, not raised.

The real engine is used for the firing test — the bridge is the seam under test,
not a mock of it.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_gmail import FakeGmail, raw_message  # noqa: E402
from navig_email import state as S, tasks_bridge, watch as W  # noqa: E402
from navig_email.space import MailroomPaths  # noqa: E402

# This worktree's plugins + core. navig-tasks is NOT a dependency of navig-email:
# the bridge imports it lazily, so the test adds it explicitly.
_WORKTREE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_WORKTREE / "core"))
sys.path.insert(0, str(_WORKTREE / "plugins" / "navig-tasks"))

RULES = [
    {
        "id": "support",
        "name": "Support",
        "match": {"to": "support@cybesis.com"},
        "actions": ["label:Cybesis/Support", "notify:telegram"],
    }
]


@pytest.fixture
def space(tmp_path) -> MailroomPaths:
    root = tmp_path / "space"
    (root / ".navig").mkdir(parents=True)
    return MailroomPaths(root)


@pytest.fixture
def box(monkeypatch):
    fake = FakeGmail("me@gmail.com")
    fake.add(
        raw_message(
            "old1",
            thread="t0",
            frm="a@b.c",
            to="me@gmail.com",
            subject="old",
            date="2026-09-01T10:00:00",
            labels=["INBOX"],
        )
    )
    import navig_email.account as acct

    async def _connector(account=None):
        return fake

    monkeypatch.setattr(acct, "connector", _connector)
    return fake


def _notify(monkeypatch, result=True):
    sent: list[str] = []
    import navig.messaging.notify_operator as no

    def fake(text, **kw):
        sent.append(text)
        return result

    monkeypatch.setattr(no, "notify_operator", fake)
    return sent


async def _no_gateway(messages):
    raise AssertionError("the default bridge path must not POST to the gateway")


def _add_new_mail(box: FakeGmail) -> None:
    box.add(
        raw_message(
            "m1",
            thread="t1",
            frm="Client <c@x.io>",
            to="support@cybesis.com",
            subject="Need help",
            date="2026-10-21T10:00:00",
            labels=["INBOX", "UNREAD"],
            body="Hello, the invoice is wrong.",
            snippet="Hello, the invoice is wrong.",
        )
    )
    box.add(
        raw_message(
            "m2",
            thread="t2",
            frm="noreply@caf.fr",
            to="me@gmail.com",
            subject="Votre dossier",
            date="2026-10-21T11:00:00",
            labels=["INBOX"],
            body="Votre dossier est prêt.",
        )
    )


# ── the shape handed to the engine ─────────────────────────────────────────


def test_event_messages_are_minimal_and_stable():
    rows = tasks_bridge.event_messages(
        [
            {
                "id": "m1",
                "message_id": "<m1@x>",
                "from": "Client <c@x.io>",
                "subject": "Need help",
                "labels": ["INBOX", "Label_7"],
                "snippet": "hello",
                "body": "x" * (tasks_bridge.MAX_BODY_CHARS + 500),
                "date": "2026-10-21T10:00:00+00:00",
                # Everything below must NOT cross the seam.
                "headers": {"authorization": "Bearer nope"},
                "attachment_names": ["invoice.pdf"],
                "has_attachment": True,
                "to": "support@cybesis.com",
            }
        ]
    )
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == {
        "id",
        "message_id",
        "from",
        "subject",
        "labels",
        "snippet",
        "body",
        "received_at",
    }
    assert row["id"] == "m1" and row["received_at"] == "2026-10-21T10:00:00+00:00"
    assert row["labels"] == ["INBOX", "Label_7"]
    assert len(row["body"]) == tasks_bridge.MAX_BODY_CHARS
    assert "attachments" not in row and "headers" not in row


def test_event_messages_ignore_malformed_input():
    assert tasks_bridge.event_messages(None) == []
    assert tasks_bridge.event_messages("nope") == []
    assert tasks_bridge.event_messages([None, 7, {}, {"id": ""}]) == []
    # A string where the shaper always writes a list is malformed, not a label.
    rows = tasks_bridge.event_messages([{"message_id": "rfc-1", "labels": "Important"}])
    assert [row["id"] for row in rows] == ["rfc-1"]
    assert rows[0]["labels"] == []


def test_empty_batch_is_a_no_op():
    report = asyncio.run(tasks_bridge.publish([]))
    assert report["status"] == "empty" and report["messages"] == 0


# ── the watch pass ─────────────────────────────────────────────────────────


def test_watch_hands_every_new_message_over_once(space, box, monkeypatch):
    sent = _notify(monkeypatch)
    calls: list[list[dict]] = []

    async def fake_publish(messages, **kwargs):
        calls.append(messages)
        return {"status": "in-process", "messages": len(messages), "fired": 0, "skipped": 0}

    monkeypatch.setattr(tasks_bridge, "publish", fake_publish)
    monkeypatch.setattr(tasks_bridge, "_post_gateway", _no_gateway)

    # Seeding a fresh install must not announce (or trigger on) the backlog.
    asyncio.run(W.run(space, RULES, dry_run=False))
    assert calls == []

    _add_new_mail(box)
    res = asyncio.run(W.run(space, RULES, dry_run=False))

    assert res.new == 2 and res.matched == 1 and res.notified is True and len(sent) == 1
    assert res.tasks["status"] == "in-process"
    assert len(calls) == 1, "one bridge call per pass, not one per message"
    assert [row["id"] for row in calls[0]] == ["m1", "m2"]
    assert len({row["id"] for row in calls[0]}) == 2

    # The label the rule applied is visible to a task trigger on the same pass,
    # as both the name a person writes and the Gmail id.
    assert "Cybesis/Support" in calls[0][0]["labels"]
    assert any(str(label).startswith("Label_") for label in calls[0][0]["labels"])
    assert calls[0][1]["labels"] == ["INBOX"]

    # A second pass with nothing new hands over nothing.
    asyncio.run(W.run(space, RULES, dry_run=False))
    assert len(calls) == 1


def test_dry_run_does_not_publish(space, box, monkeypatch):
    _notify(monkeypatch)
    calls: list[list[dict]] = []

    async def fake_publish(messages, **kwargs):
        calls.append(messages)
        return {"status": "in-process"}

    monkeypatch.setattr(tasks_bridge, "publish", fake_publish)
    asyncio.run(W.run(space, RULES, dry_run=False))
    _add_new_mail(box)
    asyncio.run(W.run(space, RULES, dry_run=True))
    assert calls == []


def test_absent_navig_tasks_never_breaks_the_watch(space, box, monkeypatch):
    sent = _notify(monkeypatch)

    def absent():
        raise ImportError("No module named 'navig_tasks'")

    blocked: list[str] = []

    async def no_network(messages):
        blocked.append("called")
        raise AssertionError("the default path must not POST to the gateway")
    monkeypatch.setattr(tasks_bridge, "_engine_module", absent)
    monkeypatch.setattr(tasks_bridge, "_post_gateway", no_network)
    monkeypatch.delenv(tasks_bridge.HTTP_FALLBACK_ENV, raising=False)

    asyncio.run(W.run(space, RULES, dry_run=False))  # seed
    _add_new_mail(box)
    res = asyncio.run(W.run(space, RULES, dry_run=False))

    # Mail delivery still happened; the bridge reports honestly and stops there.
    assert res.new == 2 and res.matched == 1 and res.notified is True and len(sent) == 1
    assert res.tasks["status"] == "unavailable"
    assert "not installed" in res.tasks["reason"]
    assert blocked == []
    assert S.load(space, "me@gmail.com")["history_id"] == str(box.history_id)


def test_a_split_install_can_opt_into_the_gateway(monkeypatch):
    """watch interpreter without the plugin → opt-in HTTP bridge, still no real network."""
    calls: list[list[dict]] = []

    def absent():
        raise ImportError("No module named 'navig_tasks'")

    async def fake_gateway(messages):
        calls.append(messages)
        return {"status": "gateway", "messages": len(messages), "fired": 1, "skipped": 0}

    monkeypatch.setattr(tasks_bridge, "_engine_module", absent)
    monkeypatch.setattr(tasks_bridge, "_post_gateway", fake_gateway)
    report = asyncio.run(
        tasks_bridge.publish([{"id": "m1", "from": "a@b.c"}], http_fallback=True)
    )
    assert report["status"] == "gateway" and report["fired"] == 1
    assert len(calls) == 1 and calls[0][0]["id"] == "m1"


def test_the_default_bridge_path_does_not_touch_the_gateway(tmp_path, monkeypatch):
    from navig_tasks.store import TasksStore

    store = TasksStore(tmp_path / "tasks.db")
    try:
        monkeypatch.setattr(tasks_bridge, "_post_gateway", _no_gateway)
        report = asyncio.run(
            tasks_bridge.publish(
                [{"id": "m1", "from": "a@b.c", "subject": "s", "labels": ["INBOX"]}],
                store=store,
                config={},
            )
        )
        assert report["status"] == "in-process"
    finally:
        store.close()


# ── the real engine: one fire, whatever the replay ─────────────────────────


def test_the_same_delivery_fires_a_trigger_only_once(tmp_path):
    from datetime import datetime, timezone

    from navig_tasks import engine
    from navig_tasks.store import TasksStore

    now = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)
    store = TasksStore(tmp_path / "tasks-bridge.db")
    try:
        trigger = engine.add_trigger(
            store,
            project="NAVIG",
            kind="email",
            config={"matcher": {"subject": "help"}},
            now=now,
            config_root={},
        )
        message = {
            "id": "gmail-msg-1",
            "from": "Client <c@x.io>",
            "subject": "Need help",
            "labels": ["INBOX"],
            "snippet": "hello",
            "body": "hello",
            "date": "2026-10-21T10:00:00+00:00",
        }

        first = asyncio.run(
            tasks_bridge.publish(
                [message], store=store, now=now, config={}, http_fallback=False
            )
        )
        second = asyncio.run(
            tasks_bridge.publish(
                [message], store=store, now=now, config={}, http_fallback=False
            )
        )

        assert first["status"] == "in-process"
        assert first["messages"] == 1 and first["fired"] == 1
        assert second["fired"] == 0 and second["skipped"] == 1
        assert store.has_claim(f"email:{trigger['id']}:gmail-msg-1")
        fired = [row for row in store.list_events(limit=50) if row["kind"] == "trigger.fired"]
        assert len(fired) == 1
    finally:
        store.close()
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(store.db_path) + suffix)
            path.unlink(missing_ok=True)