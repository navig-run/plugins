"""Routine mail from one sender is one card that grows without a sound."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone

import pytest

from navig_email import actions, edge, filters, grouping, tg, watch
from navig_email.space import MailroomPaths

STORE = "Microsoft Partner Center <msftpc@microsoft.com>"


def _mail(n: int, subject: str = "", **kw) -> dict:
    return {
        "id": f"m{n}", "thread_id": f"t{n}", "from": STORE, "mailbox": "box@example.com",
        "subject": subject or f"Your submission for your app Demo {n} Screensaver has been successfully processed",
        "body": "Good news. Your submission has been processed.", "date": "2026-12-29T01:00:00+00:00",
        "url": f"https://mail.example/m{n}", "automated": True, **kw,
    }


def _announce(*items: dict) -> bool:
    out = actions.Outcome()
    return all(watch._deliver(batch, quiet, out, "") for batch, quiet in watch._batches(list(items)))


def _rows() -> list[dict]:
    from navig.notify import feed

    return feed.list_items()


def _labels(rows) -> list[str]:
    return [b["text"] for row in rows for b in row]


class Chat:
    """Presses a button of the only card in the chat."""

    def __init__(self, telegram) -> None:
        self.telegram = telegram
        self.said: list[str] = []

    def press(self, label: str) -> None:
        (number, card), = self.telegram.chat.items()
        data = next(b["callback_data"] for row in card["rows"] for b in row if label in b["text"])
        query = {"id": "q", "data": data, "from": {"id": 42}, "message": {
            "message_id": number, "chat": {"id": 42}, "text": card["text"],
            "reply_markup": {"inline_keyboard": card["rows"]}}}
        asyncio.run(tg.handle(self, query, data))

    async def _api_call(self, method, payload):
        if method == "answerCallbackQuery":
            self.said.append(payload["text"])
            return True
        if method == "editMessageReplyMarkup":
            payload = {**payload, "text": self.telegram.chat[payload["message_id"]]["text"]}
        return self.telegram.call(method, payload)["ok"] or None


def test_twenty_store_mails_ring_once_and_read_as_a_list(telegram):
    for n in range(1, 21):
        assert _announce(_mail(n))
    assert telegram.rang == 1
    (card,) = telegram.chat.values()
    head, what, *lines = card["text"].split("\n")
    assert head == "🔔 <b>Microsoft Partner Center</b> · 20" and what == "<i>Submission processed</i>"
    assert "• Demo 20 Screensaver" in lines and lines.count("<i>and 5 earlier</i>") == 1
    assert _labels(card["rows"]) == ["📖 Read", "🔔 Filter", "🗄 Archive all", "✕ Close"]
    (row,) = _rows()
    assert row["title"] == "🔔 Microsoft Partner Center · 20" and not row["read"]
    assert len(row["data"]["actions"]) == grouping.SHOWN


def test_one_mail_is_one_line(telegram):
    _announce(_mail(1))
    assert telegram.cards[0].startswith("🔔 <b>Microsoft Partner Center</b>\nSubmission processed: Demo 1 Screensaver\n")


def test_mails_of_one_pass_come_as_one_card(telegram):
    _announce(*(_mail(n, f"IARC Live Rating Notice: Demo {n}", **{"from": "IARC Content Ratings <n@iarc.example>"})
                for n in range(7)))
    assert telegram.rang == 1 and "Age rating assigned" in telegram.cards[0]


def test_a_closed_card_is_not_reopened(telegram):
    _announce(_mail(1))
    Chat(telegram).press("Close")
    assert not telegram.chat
    _announce(_mail(2))
    assert telegram.rang == 2 and "Demo 1" not in telegram.cards[0]


def test_a_quiet_spell_starts_a_new_card(telegram, monkeypatch):
    _announce(_mail(1))
    monkeypatch.setattr(grouping, "WINDOW", timedelta(0))
    _announce(_mail(2))
    assert telegram.rang == 2


def test_the_same_mail_again_changes_nothing(telegram):
    _announce(_mail(1))
    assert _announce(_mail(1)) and "· 2\n" not in telegram.cards[0]


@pytest.mark.parametrize("subject,body", [
    ("Your submission for your app Demo 9 has failed certification", "It was rejected."),
    ("Your payout statement: payment sent", "We sent money."),
    ("Your account", "You must submit your tax documents before 31 December 2026."),
])
def test_a_problem_money_or_a_task_rings_on_its_own(telegram, subject, body):
    _announce(_mail(1))
    _announce(_mail(2, subject, body=body))
    assert telegram.rang == 2 and len(telegram.chat) == 2


def test_people_are_never_grouped(telegram):
    person = {"from": "Mia <mia@example.com>", "automated": False, "body": "See you there."}
    _announce(_mail(1, "Re: plans for the summer trip", **person))
    _announce(_mail(2, "Re: plans for the summer trip", **person))
    _announce(_mail(3, "Lunch on Friday?", **person))
    assert telegram.rang == 3


def test_a_pattern_groups_mail_that_does_not_say_it_is_automatic(telegram):
    for n in (1, 2):
        _announce(_mail(n, f"Nightly build number {n} is ready to install", automated=False))
    assert telegram.rang == 1
    assert "<i>Nightly build number … is ready to install</i>\n• 1\n• 2" in telegram.cards[0]


def test_only_in_navig_os_grows_there_and_sends_nothing(telegram):
    filters.set_mode("msftpc@microsoft.com", filters.FEED)
    _announce(_mail(1))
    _announce(_mail(2))
    assert not telegram.chat
    (row,) = _rows()
    assert row["title"].endswith("· 2")


def test_equal_subjects_are_counted():
    card = grouping.render([_mail(n, "Backup finished") for n in range(3)])
    assert "• Backup finished ×3" in card


def test_read_asks_which_one_and_archive_all_clears_the_card(telegram, monkeypatch):
    from navig_email import message_actions

    moved = []

    async def move(message, account, *, archive):
        moved.append((message, account, archive))

    monkeypatch.setattr(message_actions, "move", move)
    _announce(_mail(1), _mail(2))
    chat = Chat(telegram)
    chat.press("Read")
    (card,) = telegram.chat.values()
    assert _labels(card["rows"]) == ["Demo 2 Screensaver", "Demo 1 Screensaver", "↩ Back"]
    chat.press("Back")
    chat.press("Archive all")
    assert moved == [("m1", "box@example.com", True), ("m2", "box@example.com", True)] and not telegram.chat


def test_a_refused_archive_keeps_the_card(telegram, monkeypatch):
    from navig_email import message_actions

    async def move(*_a, **_k):
        raise message_actions.MessageError("This mailbox cannot do that.")

    monkeypatch.setattr(message_actions, "move", move)
    _announce(_mail(1), _mail(2))
    chat = Chat(telegram)
    chat.press("Archive all")
    assert telegram.chat and chat.said[-1] == "This mailbox cannot do that."


def test_the_stored_group_keeps_no_text_and_is_dropped_when_closed(telegram, monkeypatch):
    from navig_email.store import get_store

    _announce(_mail(1))
    key = "mail.group:msftpc@microsoft.com"
    assert "Good news" not in get_store().meta_get(key)
    later = datetime.now(timezone.utc) + grouping.WINDOW + timedelta(minutes=1)
    monkeypatch.setattr(grouping, "datetime", type("D", (datetime,), {"now": classmethod(lambda cls, tz=None: later)}))
    grouping.forget_closed()
    assert get_store().meta_get(key) == ""


# ── alias mail: one announcer ───────────────────────────────────────────────


def _space(tmp_path, announce: str) -> MailroomPaths:
    (tmp_path / ".navig").mkdir()
    (tmp_path / ".navig" / "config.yaml").write_text(
        f"mailroom:\n  edge:\n    url: https://edge.example\n    announce: {announce}\n", encoding="utf-8")
    return MailroomPaths(tmp_path)


def test_the_worker_or_the_watch_announces_alias_mail_never_both(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    watching, posting = _space(tmp_path / "a", "watch"), _space(tmp_path / "b", "worker")
    assert "support" in edge.announced_aliases(watching)
    assert edge.deploy_vars(watching)["NOTIFY_ALIASES"] == "none"
    assert edge.announced_aliases(posting) == frozenset()
    assert "NOTIFY_ALIASES" not in edge.deploy_vars(posting)


def test_alias_mail_in_spam_is_only_recorded():
    out = actions.Outcome()
    actions.announce_alias({"id": "a", "alias": "support", "from": "x@y.example", "subject": "Hi", "labels": ["SPAM"]}, out=out)
    actions.announce_alias({"id": "b", "alias": "support", "from": "x@y.example", "subject": "Hi", "labels": ["INBOX"]}, out=out)
    assert [(batch[0]["id"], quiet) for batch, quiet in watch._batches(out.items)] == [("b", False), ("a", True)]
    assert re.search(r"support@", out.notifications[0])
