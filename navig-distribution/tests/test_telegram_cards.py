"""Outreach review cards: the screens, the send, Approve and Reject — with no network.

The approve path runs the REAL ``post_approved`` so the fail-closed gate is exercised,
with a fake Telethon session standing in for the owner's client (the same shape the
library tests use). ``serial`` is the account this install reviews with.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from navig.telegram import cards
from navig.telegram.cards import Action, Context

from navig_distribution import telegram_cards
from navig_distribution import telegram_outreach as outreach

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
OLD_ACCOUNT = "2026-01-01T00:00:00Z"


class FakeChat:
    def __init__(self, chat_id: int) -> None:
        self.id = chat_id
        self.username = "gaze_testers"


class FakeMessage:
    def __init__(self, message_id: int, chat_id: int = -1001) -> None:
        self.id = message_id
        self.chat_id = chat_id
        self.chat = FakeChat(chat_id)


class FakeSession:
    """A sync stand-in for Telethon: the only transport the approve path can reach."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self._next = 100

    def send_message(self, chat: str, text: str) -> FakeMessage:
        self._next += 1
        self.sent.append({"chat": chat, "text": text, "message_id": self._next})
        return FakeMessage(self._next)


class FakeChannel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def _api_call(self, method, payload):
        self.calls.append((method, dict(payload)))
        return {"message_id": 1}

    def text(self, method: str = "editMessageText") -> str:
        """The body the operator sees — classic or rich.

        A card is delivered rich-first, so ``editMessageText``/``sendMessage`` carry
        ``rich_message.html`` instead of ``text``; reading only ``text`` raised KeyError
        the moment the rich body landed.
        """
        payload = next(payload for name, payload in self.calls if name == method)
        if "text" in payload:
            return payload["text"]
        return str((payload.get("rich_message") or {}).get("html") or "")

    def flat_buttons(self, method: str = "editMessageText") -> list[dict]:
        payload = next(payload for name, payload in self.calls if name == method)
        return [
            button
            for row in payload["reply_markup"]["inline_keyboard"]
            for button in row
        ]


class FakeSender:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object, Context]] = []

    async def __call__(self, chat_id, screen, context):
        self.calls.append((chat_id, screen, context))
        return {"message_id": 500 + len(self.calls)}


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
def store_path(tmp_path):
    return tmp_path / "telegram.json"


@pytest.fixture()
def review(store_path, monkeypatch):
    """An isolated queue with one reviewed draft for GAZE, reached at the patched path."""
    monkeypatch.setattr(outreach, "config_path", lambda path=None: store_path)
    cfg = outreach.load_config(store_path)
    outreach.add_account(
        "serial",
        created_at=OLD_ACCOUNT,
        daily_limit=5,
        spacing_min_minutes=0,
        spacing_max_minutes=0,
        config=cfg,
        path=store_path,
    )
    target = outreach.add_target(
        "gaze", "@gaze_testers", title="GAZE testers", config=cfg, path=store_path
    )
    draft = outreach.create_draft(
        "gaze",
        target["id"],
        "Hi! GAZE needs testers for its Play closed test.\nOpt in: https://gaze.example/optin",
        config=cfg,
        path=store_path,
    )
    return {"cfg": cfg, "target": target, "draft": draft, "path": store_path}


def _reload(store_path) -> dict:
    return outreach.load_config(store_path)


# ── screens ─────────────────────────────────────────────────────────────────


def test_the_summary_offers_open_and_close(review):
    screen = telegram_cards.summary_screen(
        review["draft"], review["target"], account="serial"
    )
    text, rows = cards.render(screen, Context("dist", review["draft"]["id"]))

    assert screen.kind == cards.SUMMARY
    assert "GAZE testers" in text and "State: draft" in text
    assert "Awaiting approval" in text
    assert "Preview:" in text
    assert [button["text"] for button in rows[-1]] == ["Open", "Close"]
    assert cards.parse(rows[-1][0]["callback_data"]) == (
        "dist",
        "open",
        review["draft"]["id"],
    )


def test_the_detail_shows_the_rendered_words_and_every_decision(review):
    screen = telegram_cards.detail_screen(
        review["draft"], review["target"], account="serial"
    )
    text, rows = cards.render(screen, Context("dist", review["draft"]["id"]))

    assert screen.kind == cards.DETAIL
    assert "https://gaze.example/optin" in text
    assert f"approve {review['draft']['id']}" in text
    assert [[button["text"] for button in row] for row in rows] == [
        ["Approve and post", "Reject"],
        ["Back", "Close"],
    ]
    assert cards.parse(rows[0][0]["callback_data"]) == (
        "dist",
        "approve",
        _approve_key(review),
    )


def test_the_summary_carries_a_rich_sheet_instead_of_lines(review):
    screen = telegram_cards.summary_screen(
        review["draft"], review["target"], account="serial"
    )
    rich = screen.rich_body

    assert "<table bordered striped>" in rich
    assert "<th>Target</th><td>GAZE testers (@gaze_testers)</td>" in rich
    assert "<th>Account</th><td>serial</td>" in rich
    assert "<th>State</th><td>draft</td>" in rich
    assert "<blockquote>Hi! GAZE needs testers" in rich
    assert "Preview:" not in rich


def test_the_detail_quotes_the_words_and_prints_the_command_as_code(review):
    screen = telegram_cards.detail_screen(
        review["draft"], review["target"], account="serial"
    )
    rich = screen.rich_body

    assert "<blockquote>Hi! GAZE needs testers" in rich
    assert (
        '<pre><code class="language-bash">navig distribution telegram approve' in rich
    )
    assert "Approve in NAVIG:</p>" in rich


def test_the_rich_sheet_escapes_a_target_title(review):
    target = dict(review["target"], title="GAZE <testers> & co")
    screen = telegram_cards.summary_screen(review["draft"], target, account="serial")

    assert "GAZE &lt;testers&gt; &amp; co" in screen.rich_body


# ── sending the review ──────────────────────────────────────────────────────


def test_review_sends_one_card_per_draft_and_records_its_message(review):
    sender = FakeSender()

    receipts = telegram_cards.send_review_cards(
        draft=review["draft"]["id"],
        chat=42,
        sender=sender,
    )

    assert len(sender.calls) == 1 and receipts[0]["ok"] is True
    chat_id, screen, context = sender.calls[0]
    assert str(chat_id) == "42" and screen.kind == cards.SUMMARY
    assert context.prefix == "dist" and context.key == review["draft"]["id"]
    saved = _reload(review["path"])["drafts"][0]
    assert saved["state"] == "sent_for_review"
    assert saved["review_message_id"] == receipts[0]["message_id"] == 501


def test_review_picks_up_a_draft_already_marked_for_review(review):
    sender = FakeSender()
    telegram_cards.send_review_cards(
        draft=review["draft"]["id"], chat=42, sender=sender
    )

    again = telegram_cards.send_review_cards(chat=42, sender=FakeSender())

    assert [receipt["draft"]["id"] for receipt in again] == [review["draft"]["id"]]


def test_a_dry_run_renders_the_keyboard_and_sends_nothing(review):
    sender = FakeSender()

    receipts = telegram_cards.send_review_cards(
        draft=review["draft"]["id"], dry_run=True
    )

    assert sender.calls == []
    assert receipts[0]["dry_run"] is True
    assert {button["text"] for button in receipts[0]["keyboard"][-1]} == {
        "Open",
        "Close",
    }
    assert _reload(review["path"])["drafts"][0]["state"] == "draft"


# ── Approve ─────────────────────────────────────────────────────────────────


def _wire_fake_transport(review, monkeypatch):
    fake = FakeSession()
    real_post = outreach.post_approved

    def post(draft_id, *, account=None, **kwargs):
        # No config dict: post_approved must reload AFTER approve() wrote the yes.
        return real_post(
            draft_id, account=account, client=fake, path=review["path"], now=NOW
        )

    monkeypatch.setattr(outreach, "post_approved", post)
    return fake


def _approve_key(review) -> str:
    """The key of the Approve button on the card drawn from the draft as it is now."""
    screen = telegram_cards.detail_screen(
        review["draft"], review["target"], account="serial"
    )
    return cards.parse(screen.rows[0][0].callback_data)[2]


@pytest.mark.parametrize("card", ["edited since", "sent before the tag"])
def test_approve_refuses_words_the_card_did_not_show(review, monkeypatch, card):
    fake = _wire_fake_transport(review, monkeypatch)
    key = _approve_key(review)
    if card == "sent before the tag":
        key = review["draft"]["id"]
    else:
        stored = _reload(review["path"])
        stored["drafts"][0]["body"] += " And now words nobody read."
        outreach._save(stored, review["path"])

    screen = asyncio.run(
        telegram_cards.handle(Action(prefix="dist", action="approve", key=key))
    )

    assert not fake.sent
    saved = _reload(review["path"])["drafts"][0]
    assert saved["state"] == "draft" and not saved.get("approved_hash")
    assert screen.kind == cards.DETAIL
    assert screen.body.startswith("Not approved")

    # The redrawn card works: its Back button keeps the pressed key, and its own
    # Approve posts the words it now shows.
    back = asyncio.run(
        telegram_cards.handle(Action(prefix="dist", action="back", key=key))
    )
    assert back.kind == cards.SUMMARY
    fresh = cards.parse(screen.rows[0][0].callback_data)[2]
    asyncio.run(
        telegram_cards.handle(Action(prefix="dist", action="approve", key=fresh))
    )
    assert len(fake.sent) == 1
    if card == "edited since":
        assert "words nobody read" in fake.sent[0]["text"]


def test_approve_records_the_yes_then_posts_through_the_gate(review, monkeypatch):
    fake = _wire_fake_transport(review, monkeypatch)
    seen: dict[str, object] = {}
    real_approve = outreach.approve

    def approve(draft_id, **kwargs):
        seen["approved"] = draft_id
        return real_approve(draft_id, config=review["cfg"], path=review["path"])

    monkeypatch.setattr(outreach, "approve", approve)

    screen = asyncio.run(
        telegram_cards.handle(
            Action(prefix="dist", action="approve", key=_approve_key(review))
        )
    )

    assert seen["approved"] == review["draft"]["id"], (
        "the yes must be recorded before the post"
    )
    assert fake.sent and "GAZE needs testers" in fake.sent[0]["text"]
    assert screen.kind == cards.RESULT
    assert "Posted" in screen.title
    assert "t.me/gaze_testers" in screen.body
    saved = _reload(review["path"])["drafts"][0]
    assert saved["state"] == "posted" and saved["message_id"] == 101


def test_approve_shows_the_gates_blockers_verbatim(review, monkeypatch):
    """A target that cannot pass the gate must not pretend to have posted."""
    outreach.set_target_enabled(
        review["target"]["id"], False, config=review["cfg"], path=review["path"]
    )
    _wire_fake_transport(review, monkeypatch)

    screen = asyncio.run(
        telegram_cards.handle(
            Action(prefix="dist", action="approve", key=_approve_key(review))
        )
    )

    assert screen.kind == cards.RESULT
    assert "gate blocked it" in screen.title
    assert "the target is disabled; enable it before posting" in screen.body
    assert _reload(review["path"])["drafts"][0]["state"] != "posted"


def test_approve_on_a_missing_draft_is_an_honest_result(review):
    screen = asyncio.run(
        telegram_cards.handle(
            Action(prefix="dist", action="approve", key="draft-doesnotexist")
        )
    )

    assert screen.kind == cards.RESULT
    assert "another machine" in screen.title
    # The body must name where it looked, or an operator cannot tell a deleted
    # draft from one created on a different host.
    assert "draft-doesnotexist" in screen.body
    assert "distribution" in screen.body


# ── Reject ──────────────────────────────────────────────────────────────────


def test_reject_asks_for_a_reason_and_the_next_message_records_it(review):
    cards.register_card_action("dist", telegram_cards.handle)
    channel = FakeChannel()

    prompt = asyncio.run(
        telegram_cards.handle(
            Action(
                prefix="dist",
                action="reject",
                key=review["draft"]["id"],
                chat_id=42,
                message_id=7,
                user_id=42,
            )
        )
    )
    assert "Reply with the reason" in prompt.body
    assert cards.has_pending_reply(42, 42)

    consumed = asyncio.run(
        cards.consume_reply(
            channel,
            {
                "text": "Too salesy for that group",
                "chat": {"id": 42},
                "from": {"id": 42},
            },
        )
    )

    assert consumed is True
    assert "Rejected" in channel.text()
    saved = _reload(review["path"])["drafts"][0]
    assert saved["state"] == "rejected"
    assert saved["reviewer_note"] == "Too salesy for that group"


def test_a_slash_command_does_not_become_a_rejection_reason(review):
    cards.register_card_action("dist", telegram_cards.handle)
    asyncio.run(
        telegram_cards.handle(
            Action(
                prefix="dist",
                action="reject",
                key=review["draft"]["id"],
                chat_id=42,
                message_id=7,
                user_id=42,
            )
        )
    )

    assert (
        asyncio.run(
            cards.consume_reply(
                FakeChannel(),
                {"text": "/status", "chat": {"id": 42}, "from": {"id": 42}},
            )
        )
        is False
    )
    assert _reload(review["path"])["drafts"][0]["state"] == "draft"


# ── the press router ────────────────────────────────────────────────────────


def test_open_edits_the_card_in_place_with_approve_and_reject(review):
    cards.register_card_action("dist", telegram_cards.handle)
    channel = FakeChannel()
    data = cards.encode("dist", "open", review["draft"]["id"])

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
    assert "GAZE needs testers" in channel.text()
    assert [button["text"] for button in channel.flat_buttons()] == [
        "Approve and post",
        "Reject",
        "Back",
        "Close",
    ]


def test_reject_then_close_deletes_the_card(review):
    cards.register_card_action("dist", telegram_cards.handle)
    channel = FakeChannel()
    asyncio.run(
        telegram_cards.handle(
            Action(
                prefix="dist",
                action="reject",
                key=review["draft"]["id"],
                chat_id=42,
                message_id=7,
                user_id=42,
            )
        )
    )
    assert cards.has_pending_reply(42, 42), "the prompt is waiting"

    data = cards.encode("dist", "close", review["draft"]["id"])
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

    assert ("deleteMessage", {"chat_id": 42, "message_id": 7}) in channel.calls
    assert "editMessageText" not in [method for method, _ in channel.calls]
    assert not cards.has_pending_reply(42, 42), "closing the card cancels its prompt"
    assert _reload(review["path"])["drafts"][0]["state"] == "draft"


def test_the_review_cli_previews_cards_without_sending(review):
    from typer.testing import CliRunner

    from navig_distribution.commands.distribution import distribution_app

    result = CliRunner().invoke(distribution_app, ["telegram", "review", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "Review preview" in result.output
    assert "Outreach draft" in result.output
    assert _reload(review["path"])["drafts"][0]["state"] == "draft"


def test_the_review_prefix_is_registered_by_the_plugin():
    from navig_distribution import plugin

    plugin._register_telegram_cards()

    assert telegram_cards.PREFIX in cards.registered()
