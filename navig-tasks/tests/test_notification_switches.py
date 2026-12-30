"""Task notices and approval cards follow the operator's notification switches."""

from __future__ import annotations

import asyncio

import pytest

from navig_tasks import telegram_cards as T

APPROVAL = {
    "id": "apr_1", "task_id": "t1", "kind": "email_draft", "title": "Draft a reply",
    "summary": "Draft a reply", "snapshot": {}, "action": {"kind": "email_draft"},
}


def _sender(calls):
    async def send(chat, screen, context):
        calls.append(screen.title)
        return {"message_id": 9}

    return send


def _notice(calls, **kw):
    return asyncio.run(T.send_notice("Brief", "Body", sender=_sender(calls), chat="1", **kw))


@pytest.mark.parametrize("how", ["cell", "pause", "master"])
def test_a_silenced_notice_is_filed_and_not_sent(how):
    from navig.notify import feed, policy, prefs

    if how == "cell":
        prefs.set_cell("mail_digest", "telegram", False)
    elif how == "master":
        prefs.set_setting("master_enabled", False)
    else:
        policy.set_policy("mail_digest", {"paused_until": -1})
    calls: list[str] = []
    receipt = _notice(calls, type_key="mail_digest")
    assert calls == []
    assert receipt["sent"] is False and receipt["filed"] is True
    assert len(feed.list_items(limit=5, type_key="mail_digest")) == 1


def test_a_notice_is_sent_once_while_its_switch_is_on():
    calls: list[str] = []
    receipt = _notice(calls)
    assert calls == ["Brief"]
    assert receipt["sent"] is True and receipt["message_id"] == 9


def test_a_dry_run_records_nothing():
    from navig.notify import feed

    assert _notice([], dry_run=True)["dry_run"] is True
    assert feed.list_items(limit=5) == []


def test_a_silenced_approval_card_is_filed_and_not_sent():
    from navig.notify import feed, prefs

    prefs.set_cell("approval", "telegram", False)
    calls: list[str] = []
    receipt = asyncio.run(T.send_approval(APPROVAL, sender=_sender(calls), chat="1"))
    assert calls == [] and receipt["sent"] is False
    assert len(feed.list_items(limit=5, type_key="approval")) == 1
