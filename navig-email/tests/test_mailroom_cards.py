"""The mailroom notice is a card: View expands the same message, Back returns, Close collapses.

The mailroom store is isolated by the suite's conftest (``NAVIG_MAILROOM_DB``), and the
outbox notifier records events instead of sending them, so nothing here reaches Telegram.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from navig.telegram import cards
from navig.telegram.cards import Action, Context

from navig_email import mail_notify, outbox as ob, telegram_cards


class FakeChannel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def _api_call(self, method, payload):
        self.calls.append((method, dict(payload)))
        return {"message_id": 1, "ok": True}

    def text(self, method: str = "editMessageText") -> str:
        """The words the client would show: classic ``text``, or the rich body's HTML."""
        payload = next(payload for name, payload in self.calls if name == method)
        if "text" in payload:
            return payload["text"]
        return payload["rich_message"]["html"]

    def flat_buttons(self, method: str = "editMessageText") -> list[dict]:
        payload = next(payload for name, payload in self.calls if name == method)
        return [
            button
            for row in payload["reply_markup"]["inline_keyboard"]
            for button in row
        ]


@pytest.fixture(autouse=True)
def _clean_cards():
    saved = dict(cards._REGISTRY)
    cards._REGISTRY.clear()
    cards._PENDING.clear()
    cards._INFLIGHT.clear()
    yield
    cards._REGISTRY.clear()
    cards._REGISTRY.update(saved)
    cards._PENDING.clear()
    cards._INFLIGHT.clear()


@pytest.fixture()
def job():
    return ob.create(
        account="box@gmail.com",
        to="ann@client.test",
        subject="Re: hi",
        body="Hello Ann, thanks for the note.",
        thread_id="t1",
    )


def _key(event: str, job: dict) -> str:
    return telegram_cards.key_for(event, job["job_id"])


# ── screens ─────────────────────────────────────────────────────────────────


def test_the_notice_is_a_summary_with_view_and_close(job):
    screen = telegram_cards.summary_screen("needs_review", job)
    text, rows = cards.render(screen, Context("mail", _key("needs_review", job)))

    assert screen.kind == cards.SUMMARY
    assert text.startswith("NAVIG Mailroom — Reply needs your review")
    assert "To: ann@client.test" in text and "Status: Waiting for you" in text
    assert [button["text"] for button in rows[-1]] == ["View", "Close"]
    assert cards.parse(rows[-1][0]["callback_data"]) == (
        "mail",
        "open",
        _key("needs_review", job),
    )
    assert all(
        len(button["callback_data"].encode()) <= 64
        for row in rows
        for button in row
        if "callback_data" in button
    )


def test_the_thread_link_survives_beside_the_card_buttons(job):
    screen = telegram_cards.summary_screen("needs_review", job)
    _text, rows = cards.render(screen, Context("mail", _key("needs_review", job)))

    links = [button for row in rows for button in row if "url" in button]
    assert links and links[0]["url"].startswith("https://mail.google.com/")


def test_the_notice_carries_a_rich_projection(job):
    """A rich client gets a field table and the state, not four `Label: value` lines."""
    screen = telegram_cards.summary_screen("needs_review", job)

    rich = getattr(screen, "rich_body", None) or ""
    assert "<table bordered striped>" in rich
    assert "<th>To</th><td>ann@client.test</td>" in rich
    assert "<b>Status:</b> Waiting for you" in rich
    assert "Read the message" not in rich  # the summary keeps the letter folded away


def test_the_detail_folds_the_letter_and_escapes_it(job):
    screen = telegram_cards.detail_screen(
        "needs_review", {**job, "body": "Hi <Ann> & co\n\nsecond"}
    )

    rich = screen.rich_body or ""
    assert "<details><summary>Read the message</summary>" in rich
    assert (
        "&lt;Ann&gt; &amp; co" in rich
    )  # escaped, and the blank line kept as two paragraphs
    assert rich.count("<p>") >= 2


def test_the_detail_shows_the_body_and_keeps_the_state_actions(job):
    scheduled = ob.approve(
        job["job_id"],
        content_hash_seen=job["content_hash"],
        send_at=ob.now_utc() + timedelta(minutes=15),
    )
    screen = telegram_cards.detail_screen("scheduled", scheduled)
    text, rows = cards.render(screen, Context("mail", _key("scheduled", job)))

    assert screen.kind == cards.DETAIL
    assert "Hello Ann, thanks for the note." in text
    texts = [button["text"] for row in rows for button in row]
    assert "Send now" in texts and "Delay 1 h" in texts and "Cancel" in texts
    assert "View" not in texts, (
        "the old View would send a second copy; the card expands itself"
    )
    assert texts[-2:] == ["Back", "Close"]


def test_a_card_opened_later_reports_the_jobs_current_state(job):
    scheduled = ob.approve(
        job["job_id"],
        content_hash_seen=job["content_hash"],
        send_at=ob.now_utc() + timedelta(minutes=15),
    )
    screen = telegram_cards.detail_screen("needs_review", scheduled)

    assert "needs your review" not in screen.title, (
        "an old notice must not claim a stale state"
    )
    assert "Reply queued" in screen.title
    assert "Status: Queued — not sent yet" in screen.body


# ── handling a press ────────────────────────────────────────────────────────


def test_view_expands_the_notice_itself(job):
    screen = asyncio.run(
        telegram_cards.handle(
            Action(prefix="mail", action="open", key=_key("needs_review", job))
        )
    )

    assert screen.kind == cards.DETAIL
    assert "Hello Ann, thanks for the note." in screen.body


def test_back_returns_to_the_summary(job):
    screen = asyncio.run(
        telegram_cards.handle(
            Action(prefix="mail", action="back", key=_key("needs_review", job))
        )
    )

    assert screen.kind == cards.SUMMARY
    assert "Reply needs your review" in screen.title


def test_a_cleared_job_is_an_honest_result(job):
    screen = asyncio.run(
        telegram_cards.handle(
            Action(prefix="mail", action="open", key="needs_review:job-doesnotexist")
        )
    )

    assert screen.kind == cards.RESULT
    assert "no longer in the mailroom" in screen.body


def test_pressing_the_card_edits_it_in_place(job):
    cards.register_card_action("mail", telegram_cards.handle)
    channel = FakeChannel()
    data = cards.encode("mail", "open", _key("needs_review", job))

    assert asyncio.run(
        cards.dispatch(
            channel,
            {
                "id": "cb",
                "data": data,
                "message": {"chat": {"id": 42}, "message_id": 7},
                "from": {"id": 42},
            },
            data,
        )
    )
    assert channel.calls[0][0] == "answerCallbackQuery"
    assert channel.calls[1][0] == "editMessageText"
    assert channel.calls[1][1]["message_id"] == 7
    assert "Hello Ann, thanks for the note." in channel.text()


def test_close_deletes_the_notice(job):
    cards.register_card_action("mail", telegram_cards.handle)
    channel = FakeChannel()
    data = cards.encode("mail", "close", _key("needs_review", job))

    asyncio.run(
        cards.dispatch(
            channel,
            {
                "id": "cb",
                "data": data,
                "message": {"chat": {"id": 42}, "message_id": 7},
                "from": {"id": 42},
            },
            data,
        )
    )

    assert channel.calls[-1] == ("deleteMessage", {"chat_id": 42, "message_id": 7})


# ── the notifier attaches the card ─────────────────────────────────────────


def test_mail_notify_attaches_the_card_keyboard(job):
    keyboard = mail_notify._keyboard(job, "needs_review")
    flat = [button for row in keyboard for button in row]

    texts = [button["text"] for button in flat]
    # The notice keeps its own View/Close last and the thread link beside them; the AI
    # read/reply row rides along when there is a letter to read.
    assert texts[-2:] == ["View", "Close"]
    assert flat[-2]["callback_data"].startswith("cd:mail:open:")
    assert flat[-1]["callback_data"].startswith("cd:mail:close:")
    assert "Open thread" in texts
    assert "🧠 Read it for me" in texts
    assert [text for text in texts if text.startswith("Reply · ")] == [
        "Reply · plain",
        "Reply · firm",
        "Reply · pirate",
    ]


def test_the_mail_prefix_is_registered_by_the_plugin():
    from navig_email import plugin

    plugin._register_telegram_cards()

    assert telegram_cards.PREFIX in cards.registered()
