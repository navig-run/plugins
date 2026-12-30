"""The Email app's Inbox and Compose on any connected mailbox, app passwords included."""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("aiohttp")

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from navig_email import mailbox, outbox as ob  # noqa: E402
from navig_email.deck_routes import mailbox as M  # noqa: E402

BASE = "/api/deck/email/mailbox"
A, B = "a@gmail.com", "b@gmail.com"


def raw(mid, ms, subject="Hello", snippet="Hi there", labels=("INBOX",)):
    return {"id": mid, "threadId": f"t-{mid}", "labelIds": list(labels), "internalDate": str(ms), "snippet": snippet,
            "payload": {"headers": [{"name": "From", "value": "Ann <ann@client.test>"},
                                    {"name": "To", "value": A}, {"name": "Subject", "value": subject}]}}


class Box:
    def __init__(self, *mails, fail=None, wait=0.0):
        self.mails, self.fail, self.wait = {m["id"]: m for m in mails}, fail, wait
        self.closed, self.asked = 0, []

    async def iter_message_ids(self, query="", *, limit=None):
        self.asked.append((query, limit))
        await asyncio.sleep(self.wait)
        if self.fail:
            raise self.fail
        return [{"id": m} for m in self.mails][:limit]

    async def get_many(self, ids):
        return [self.mails[i] for i in ids]

    def close(self):
        self.closed += 1


@pytest.fixture
def boxes(monkeypatch):
    def use(**named):
        found = {A: named["a"], **({B: named["b"]} if "b" in named else {})}

        async def connector(account=None):
            return found[account]

        monkeypatch.setattr("navig_email.account.connector", connector)
        monkeypatch.setattr("navig_email.account.linked_accounts", lambda: list(found))
        monkeypatch.setattr("navig_email.account.connected_email", lambda account=None: A)
        monkeypatch.setattr(mailbox, "_is_gmail", lambda account: True)

    return use


def one(method, path, **kw):
    async def go():
        app = web.Application()
        M.register(app, lambda h: h)
        async with TestClient(TestServer(app)) as client:
            resp = await client.request(method, BASE + path, **kw)
            return resp.status, await resp.json()

    return asyncio.run(go())


def test_every_mailbox_is_searched_and_merged_newest_first(boxes):
    a, b = Box(raw("1", 1000), raw("3", 3000, labels=("INBOX", "UNREAD"))), Box(raw("2", 2000, labels=()))
    boxes(a=a, b=b)
    status, data = one("GET", "/search?q=in:inbox")
    rows = data["data"]["results"]
    assert status == 200 and [r["message"] for r in rows] == ["3", "2", "1"]
    assert [r["account"] for r in rows] == [A, B, A]
    assert rows[0]["unread"] and rows[0]["in_inbox"] and not rows[1]["in_inbox"]
    assert "authuser=b%40gmail.com" in rows[1]["url"]
    assert a.asked == [("in:inbox", 25)] and (a.closed, b.closed) == (1, 1)


def test_one_mailbox_can_be_asked_for(boxes):
    a, b = Box(raw("1", 1000)), Box(raw("2", 2000))
    boxes(a=a, b=b)
    _status, data = one("GET", f"/search?account={B}&limit=500")
    assert [r["message"] for r in data["data"]["results"]] == ["2"]
    assert a.asked == [] and b.asked == [("", mailbox.MAX_LIMIT)]
    assert one("GET", "/search?account=stranger@x.test")[0] == 400


def test_a_dead_mailbox_is_named_and_the_others_still_answer(boxes, monkeypatch):
    monkeypatch.setattr(mailbox, "SEARCH_TIMEOUT", 0.05)
    slow = Box(raw("2", 2000), wait=5)
    boxes(a=Box(raw("1", 1000)), b=slow)
    status, data = one("GET", "/search")
    assert status == 200 and [r["message"] for r in data["data"]["results"]] == ["1"]
    assert data["data"]["errors"] == [{"account": B, "error": "did not answer in time"}]
    assert slow.closed == 1


def test_when_no_mailbox_answers_it_is_an_error_not_an_empty_inbox(boxes):
    dead = Box(fail=RuntimeError("wrong app password"))
    boxes(a=dead)
    status, data = one("GET", "/search")
    assert status == 400 and "wrong app password" in data["error"] and dead.closed == 1


def test_a_code_is_never_listed(boxes):
    boxes(a=Box(raw("1", 1000, subject="482913 is your verification code", snippet="Your code is 482913")))
    _status, data = one("GET", "/search")
    (row,) = data["data"]["results"]
    assert row["sensitive"] is True and "482913" not in str(row)


def test_a_new_email_waits_for_approval(boxes):
    boxes(a=Box())
    status, data = one("POST", "/compose", json={"to": "ann@client.test", "subject": "Hi", "body": "Text"})
    assert status == 200, data
    job = ob.require(data["data"]["job"]["job_id"])
    assert (job["state"], job["account"], job["not_before"]) == (ob.PENDING_APPROVAL, A, None)


@pytest.mark.parametrize("bad", [{"to": ""}, {"to": "nobody"}, {"body": " "}, {"account": "stranger@x.test"}])
def test_a_bad_new_email_is_refused_and_leaves_nothing(boxes, bad):
    boxes(a=Box())
    status, data = one("POST", "/compose", json={"to": "ann@client.test", "subject": "Hi", "body": "Text", **bad})
    assert status == 400 and data["error"]
    assert ob.list_jobs(limit=10) == []
