"""One received email, acted on from the Feed: the notice carries which email it is about, and
the routes archive, read and draft. Codes and security mail are never read out or answered."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("aiohttp")

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from navig_email import message_actions as mail, outbox as ob  # noqa: E402
from navig_email.deck_routes import mailroom as M  # noqa: E402

BASE = "/api/deck/email/mailroom/message"
PLAIN = {"id": "m1", "thread_id": "t1", "mailbox": "box@gmail.com", "subject": "Quote for March",
         "from": "Ann <ann@client.test>", "url": "https://mail.google.com/mail/#all/t1"}


class Box:
    """A mailbox with one message; records what was changed."""

    def __init__(self, subject="Quote for March", body="Can you send it by Friday?"):
        self.changes: list[dict] = []
        self.resource = SimpleNamespace(id="m1", title=subject, preview="", url=PLAIN["url"], timestamp="",
                                        metadata={"from": PLAIN["from"], "to": "box@gmail.com", "body": body})

    async def modify_message(self, mid, *, add=None, remove=None):
        self.changes.append({"id": mid, "add": add, "remove": remove})
        return SimpleNamespace(success=True, error="")

    async def fetch(self, _mid):
        return self.resource


def _use(monkeypatch, box, asked=None):
    async def connector(account=None):
        if asked is not None:
            asked.append(account)
        return box

    monkeypatch.setattr("navig_email.account.connector", connector)


@pytest.fixture(autouse=True)
def _no_drafts():
    mail._drafts.clear()
    yield
    mail._drafts.clear()


def session(steps):
    app = web.Application()
    M.register(app, lambda h: h)

    async def _go():
        async with TestClient(TestServer(app)) as client:
            async def call(method, path, **kw):
                resp = await client.request(method, path, **kw)
                return resp.status, await resp.json()

            return await steps(call)

    return asyncio.run(_go())


def one(method, path, **kw):
    return session(lambda call: call(method, path, **kw))


def test_a_notice_names_its_email_for_the_feed():
    (row,) = mail.feed_actions([PLAIN])
    assert row["route"] == mail.FEED_ROUTE and "Quote for March" in row["label"]
    assert row["body"] == {"action": "archive", "message": "m1", "thread": "t1", "account": "box@gmail.com",
                           "subject": "Quote for March", "url": PLAIN["url"], "sensitive": False}


def test_a_code_mail_never_puts_its_subject_on_the_feed_row():
    (row,) = mail.feed_actions([{**PLAIN, "subject": "482913 is your code", "priority": "otp"}])
    assert row["body"]["sensitive"] is True and "482913" not in str(row)


def test_mail_without_an_id_offers_nothing():
    assert mail.feed_actions([{"subject": "x"}]) == []


def test_archive_and_undo_act_in_the_mailbox_that_holds_the_mail(monkeypatch):
    box, asked = Box(), []
    _use(monkeypatch, box, asked)
    ref = {"message": "m1", "account": "second@example.com"}
    assert one("POST", f"{BASE}/act", json={"action": "archive", **ref})[0] == 200
    assert one("POST", f"{BASE}/act", json={"action": "unarchive", **ref})[0] == 200
    assert box.changes == [{"id": "m1", "add": None, "remove": ["INBOX"]}, {"id": "m1", "add": ["INBOX"], "remove": None}]
    assert asked == ["second@example.com"] * 2


def test_an_opened_mail_is_marked_read_and_can_be_unread_again(monkeypatch):
    box, asked = Box(), []
    _use(monkeypatch, box, asked)
    ref = {"message": "m1", "account": "second@example.com"}
    for action, unread in (("read", False), ("unread", True)):
        status, data = one("POST", f"{BASE}/act", json={"action": action, **ref})
        assert status == 200 and data["data"]["unread"] is unread
    assert box.changes == [{"id": "m1", "add": None, "remove": ["UNREAD"]}, {"id": "m1", "add": ["UNREAD"], "remove": None}]
    assert asked == ["second@example.com"] * 2


def test_a_failed_archive_says_so(monkeypatch):
    box = Box()

    async def refuse(*_a, **_k):
        return SimpleNamespace(success=False, error="insufficient scope")

    box.modify_message = refuse
    _use(monkeypatch, box)
    status, data = one("POST", f"{BASE}/act", json={"action": "archive", "message": "m1"})
    assert status == 400 and "insufficient scope" in data["error"]


def test_a_mailbox_that_cannot_archive_is_said_plainly(monkeypatch):
    _use(monkeypatch, SimpleNamespace())
    status, data = one("POST", f"{BASE}/act", json={"action": "archive", "message": "m1"})
    assert status == 400 and "mailbox type" in data["error"]


def test_unknown_action_and_missing_message_are_refused(monkeypatch):
    _use(monkeypatch, Box())
    assert one("POST", f"{BASE}/act", json={"action": "send", "message": "m1"})[0] == 400
    assert one("POST", f"{BASE}/act", json={"action": "archive"})[0] == 400


def test_reading_returns_the_text(monkeypatch):
    _use(monkeypatch, Box())
    status, data = one("GET", f"{BASE}?message=m1&account=box@gmail.com")
    assert status == 200 and data["data"]["body"] == "Can you send it by Friday?" and data["data"]["cut"] is False


def test_a_security_mail_is_not_read_out(monkeypatch):
    _use(monkeypatch, Box(subject="Security alert: new sign-in", body="secret-link"))
    status, data = one("GET", f"{BASE}?message=m1")
    assert status == 400 and "secret-link" not in str(data)


def _job(thread="t1"):
    return ob.submit(ob.create(account="box@gmail.com", to="ann@client.test", subject="Re: Quote",
                               body="Here is the quote you asked for.", thread_id=thread)["job_id"])


def test_a_draft_runs_in_the_background_once_and_then_opens(monkeypatch):
    calls = []

    async def steps(call):
        gate = asyncio.Event()

        async def slow(*_a, **_k):
            calls.append(1)
            await gate.wait()
            return _job()

        monkeypatch.setattr(mail, "draft_reply", slow)
        body = {"action": "reply", "message": "m1", "thread": "t1", "account": "box@gmail.com"}
        where = f"{BASE}/draft?message=m1&thread=t1&account=box@gmail.com"
        first = await call("POST", f"{BASE}/act", json=body)
        second = await call("POST", f"{BASE}/act", json=body)
        assert first[1]["data"]["state"] == second[1]["data"]["state"] == "drafting"
        gate.set()
        for _ in range(50):
            _, got = await call("GET", where)
            if got["data"]["state"] != "drafting":
                break
            await asyncio.sleep(0.01)
        again = await call("POST", f"{BASE}/act", json=body)
        return got["data"], again[1]["data"]

    got, again = session(steps)
    assert got["state"] == "ready" and again == got, "a second press opens the waiting draft"
    assert len(calls) == 1
    assert ob.get(got["job_id"])["state"] == ob.PENDING_APPROVAL, "a draft never sends by itself"


def test_a_failed_draft_reports_why_and_can_be_retried(monkeypatch):
    async def steps(call):
        async def fail(*_a, **_k):
            raise mail.MessageError("Draft not generated: no model")

        monkeypatch.setattr(mail, "draft_reply", fail)
        body = {"action": "reply", "message": "m1", "thread": "t1", "account": ""}
        await call("POST", f"{BASE}/act", json=body)
        await asyncio.sleep(0.02)
        _, got = await call("GET", f"{BASE}/draft?message=m1&thread=t1")
        _, retry = await call("POST", f"{BASE}/act", json=body)
        return got["data"], retry["data"]

    got, retry = session(steps)
    assert got == {"state": "failed", "error": "Draft not generated: no model"}
    assert retry["state"] == "drafting"


def test_a_cancelled_draft_is_not_offered_again():
    job = _job()
    assert mail.draft_status("m1", "t1", "box@gmail.com")["state"] == "ready"
    ob.cancel(job["job_id"])
    assert mail.draft_status("m1", "t1", "box@gmail.com") == {"state": "none"}


def test_an_older_core_still_gets_the_notice(monkeypatch):
    import navig.messaging.notify_operator as no
    from navig_email.notify_compat import notify

    seen = []
    monkeypatch.setattr(no, "notify_operator", lambda text, *, kind=None, keyboard=None: seen.append(kind) or True)
    assert notify("x", kind="mail_priority", actions=[{"id": "a"}]) and seen == ["mail_priority"]


def test_the_feed_row_keeps_the_actions(monkeypatch):
    import navig.messaging.notify_operator as no
    from navig_email.notify_compat import notify

    seen = {}
    monkeypatch.setattr(no, "notify_operator", lambda _t, **kw: seen.update(kw) or True)
    actions = mail.feed_actions([PLAIN])
    assert notify("x", kind="mail_priority", actions=actions) and seen["actions"] == actions


def test_reading_says_what_is_asked_and_the_senders_filter(monkeypatch):
    _use(monkeypatch, Box(subject="Invoice", body="Please pay the invoice by January 15, 2027. Do not reply to this email."))
    data = one("GET", f"{BASE}?message=m1")[1]["data"]
    assert data["ask"]["due"] == "2027-01-15" and data["no_reply"] is True and data["notify"] == "all"


def test_the_filter_is_set_for_whoever_sent_the_mail(monkeypatch):
    from navig_email import filters

    _use(monkeypatch, Box())
    body = {"action": "filter", "message": "m1", "mode": "off", "from": "someone@else.test"}
    status, data = one("POST", f"{BASE}/act", json=body)
    assert status == 200 and data["data"] == {"sender": "ann@client.test", "notify": "off"}
    assert filters.mode("ann@client.test") == "off" and filters.mode("someone@else.test") == "all"
    assert one("POST", f"{BASE}/act", json={**body, "mode": "loud"})[0] == 400


def test_the_calendar_refuses_a_request_that_is_not_the_owners(monkeypatch):
    monkeypatch.setattr(mail, "calendar_ready", lambda: True)
    _use(monkeypatch, Box(body="Please pay the invoice by January 15, 2027."))
    status, data = one("POST", f"{BASE}/act", json={"action": "calendar", "message": "m1"})
    assert status == 400 and "owner" in data["error"]
