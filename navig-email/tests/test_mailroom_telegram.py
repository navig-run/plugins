"""Mailroom buttons on Telegram: opaque tokens, single use, expiry, chat binding, confirm-to-send."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from fake_gmail import FakeGmail
from navig_email import outbox as ob, tg
from navig_email.space import MailroomPaths

ACCOUNTS = """
version: 1
accounts:
  - id: studio
    address: box@gmail.com
"""


class FakeChannel:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def _api_call(self, method, payload):
        self.calls.append((method, payload))
        return {"ok": True}

    def answers(self) -> list[str]:
        return [p.get("text", "") for m, p in self.calls if m == "answerCallbackQuery"]

    def sent(self) -> list[dict]:
        return [p for m, p in self.calls if m == "sendMessage"]


@pytest.fixture
def paths(tmp_path) -> MailroomPaths:
    root = tmp_path / "space"
    (root / ".navig").mkdir(parents=True)
    (root / "mailroom").mkdir(parents=True)
    (root / ".navig" / "config.yaml").write_text("mailroom: {}\n", encoding="utf-8")
    (root / "mailroom" / "accounts.yaml").write_text(ACCOUNTS, encoding="utf-8")
    return MailroomPaths(root)


@pytest.fixture
def box(monkeypatch) -> FakeGmail:
    fake = FakeGmail("box@gmail.com")

    async def factory(_a=None):
        return fake

    monkeypatch.setattr(ob, "CONNECTOR_FACTORY", factory)
    monkeypatch.setattr(ob, "ACCOUNT_CHECK", lambda _a: True)
    return fake


def scheduled(paths, delay=timedelta(minutes=15)):
    job = ob.create(account="box@gmail.com", to="ann@client.test", subject="Re: hi", body="Hello Ann, thanks.",
                    paths=paths, thread_id="t1")
    return ob.approve(job["job_id"], content_hash_seen=job["content_hash"], send_at=ob.now_utc() + delay)


def press(channel, data, chat=42):
    cq = {"id": "q", "data": data, "message": {"chat": {"id": chat}, "message_id": 1}, "from": {"id": chat}}
    asyncio.run(tg.handle(channel, cq, data))


def _find(rows, text):
    return next(b["callback_data"] for row in rows for b in row if b["text"].startswith(text) and "callback_data" in b)


def test_a_button_carries_only_an_opaque_token(paths, box):
    rows = tg.outbox_keyboard(scheduled(paths), "scheduled")
    assert rows and all(rows)
    for row in rows:
        for b in row:
            data = b["callback_data"]
            assert data.startswith("mr:") and len(data.encode()) <= 64
            assert "box@gmail.com" not in data and "ann" not in data


def test_buttons_follow_the_state(paths, box):
    ai = ["🧠 Read it for me", "Reply · plain", "Reply · firm", "Reply · pirate"]
    sch = scheduled(paths)
    texts = [b["text"] for row in tg.outbox_keyboard(sch, "scheduled") for b in row]
    assert texts == ["View", "Send now", "Delay 1 h", "Cancel", *ai]
    pending = ob.submit(ob.create(account="box@gmail.com", to="b@client.test", subject="s", body="Hello there.",
                                  paths=paths)["job_id"])
    texts = [b["text"] for row in tg.outbox_keyboard(pending, "pending_approval") for b in row]
    assert texts == ["View", "Approve · send in 15 min", "Cancel", *ai]
    ob.cancel(sch["job_id"])
    assert [b["text"] for row in tg.outbox_keyboard(ob.require(sch["job_id"]), "x") for b in row] == []


def test_the_ai_row_only_appears_when_there_is_something_to_read(paths, box):
    """A job with an empty body cannot be read or answered — the buttons would lie."""
    job = dict(scheduled(paths), body="")
    texts = [b["text"] for row in tg.outbox_keyboard(job, "needs_review") for b in row]
    assert texts[0] == "View"
    assert "🧠 Read it for me" not in texts and not any(t.startswith("Reply ·") for t in texts)


def test_cancel_once_then_already_done(paths, box):
    job = scheduled(paths)
    data = _find(tg.outbox_keyboard(job, "scheduled"), "Cancel")
    ch = FakeChannel()
    press(ch, data)
    press(ch, data)
    assert ob.require(job["job_id"])["state"] == ob.CANCELLED
    assert ch.answers()[0].startswith("Cancelled") and ch.answers()[1].startswith("Already done")
    asyncio.run(ob.tick(now=ob.now_utc() + timedelta(hours=1)))
    assert box.sent_messages == []


def test_send_now_needs_a_confirming_tap_and_sends_once(paths, box):
    job = scheduled(paths)
    ch = FakeChannel()
    press(ch, _find(tg.outbox_keyboard(job, "scheduled"), "Send now"))
    assert box.sent_messages == [] and ch.sent(), "a confirmation message must come first"
    confirm = _find(ch.sent()[-1]["reply_markup"]["inline_keyboard"], "Yes, send it now")
    press(ch, confirm)
    press(ch, confirm)  # a double tap
    assert len(box.sent_messages) == 1 and ob.require(job["job_id"])["state"] == ob.SENT
    assert "confirmed" in ch.answers()[1] and ch.answers()[2].startswith("Already done")


def test_the_confirm_button_is_bound_to_its_chat(paths, box):
    job = scheduled(paths)
    ch = FakeChannel()
    press(ch, _find(tg.outbox_keyboard(job, "scheduled"), "Send now"), chat=42)
    confirm = _find(ch.sent()[-1]["reply_markup"]["inline_keyboard"], "Yes, send it now")
    press(ch, confirm, chat=99)
    assert "another chat" in ch.answers()[-1] and box.sent_messages == []


def test_an_expired_or_unknown_button_does_nothing(paths, box):
    job = scheduled(paths)
    data = tg.make("ob.cancel", {"job": job["job_id"]}, ttl=timedelta(seconds=-1))
    ch = FakeChannel()
    press(ch, data)
    press(ch, "mr:doesnotexist")
    assert ob.require(job["job_id"])["state"] == ob.SCHEDULED
    assert "expired" in ch.answers()[0] and "no longer valid" in ch.answers()[1]


def test_approve_from_telegram_refuses_a_text_edited_since(paths, box):
    job = ob.submit(ob.create(account="box@gmail.com", to="b@client.test", subject="s", body="Hello there.",
                              paths=paths)["job_id"])
    data = _find(tg.outbox_keyboard(job, "pending_approval"), "Approve")
    ob.edit(job["job_id"], body="Hello there, edited after the notification.")
    ch = FakeChannel()
    press(ch, data)
    assert ob.require(job["job_id"])["state"] == ob.PENDING_APPROVAL
    assert ch.answers()[0].startswith("Not done")


def test_view_shows_the_exact_text(paths, box):
    job = scheduled(paths)
    ch = FakeChannel()
    press(ch, _find(tg.outbox_keyboard(job, "scheduled"), "View"))
    assert "Hello Ann, thanks." in ch.sent()[0]["text"]


def test_delay_moves_the_send(paths, box):
    job = scheduled(paths)
    before = ob.parse_iso(job["not_before"])
    ch = FakeChannel()
    press(ch, _find(tg.outbox_keyboard(job, "scheduled"), "Delay"))
    assert ob.parse_iso(ob.require(job["job_id"])["not_before"]) - before >= timedelta(minutes=59)


def test_pause_button_on_an_automatic_reply(paths, box):
    job = ob.create(account="box@gmail.com", to="b@client.test", subject="s", body="Hello there.", paths=paths,
                    origin="policy", policy_id="business-ack", reply_to_msg="m1")
    job = ob.approve(job["job_id"], content_hash_seen=job["content_hash"])
    rows = tg.outbox_keyboard(job, "scheduled")
    ch = FakeChannel()
    press(ch, _find(rows, "Pause automatic replies"))
    assert ob.pause_level() == "auto"


def test_save_and_dismiss_briefing_items(paths, box):
    from navig_email.store import get_store

    s = get_store()
    s._write("INSERT INTO digest_items (item_id, fingerprint, kind, title, first_seen) VALUES ('fp1','fp1','job','Lead QA','x')")
    save, dismiss = (b["callback_data"] for b in tg.item_buttons("fp1", "job"))
    ch = FakeChannel()
    press(ch, save)
    assert s._read_one("SELECT status FROM digest_items WHERE item_id='fp1'")[0] == "saved"
    press(ch, dismiss)
    assert s._read_one("SELECT status FROM digest_items WHERE item_id='fp1'")[0] == "dismissed"


def test_notifications_carry_action_buttons_when_the_core_routes_them(paths, box):
    from navig_email import mail_notify

    job = scheduled(paths)
    kb = mail_notify._keyboard(job, "scheduled")
    flat = [b["text"] for row in kb for b in row]
    # The notice is a card: state actions first, then the AI read/reply row, then its
    # own View/Close, then the link.
    assert flat == [
        "Send now", "Delay 1 h", "Cancel",
        "🧠 Read it for me", "Reply · plain", "Reply · firm", "Reply · pirate",
        "Open thread", "View", "Close",
    ]
    buttons = [b for row in kb for b in row if "callback_data" in b]
    assert all(b["callback_data"].startswith("mr:") for b in buttons[:7])
    assert buttons[-2]["callback_data"].startswith("cd:mail:open:")
    assert buttons[-1]["callback_data"].startswith("cd:mail:close:")


def test_every_token_press_is_audited(paths, box):
    job = scheduled(paths)
    ch = FakeChannel()
    press(ch, _find(tg.outbox_keyboard(job, "scheduled"), "Cancel"))
    from navig_email.store import get_store

    actions = [r["action"] for r in get_store().audit_rows()]
    assert "telegram.ob.cancel" in actions


# ── the AI read / reply buttons ─────────────────────────────────────────────


def _stub_model(monkeypatch, answer):
    from navig_email import llm_guard

    seen: dict = {}

    def fake_generate(messages, *, mode="summarize", **_kwargs):
        seen["mode"] = mode
        seen["system"] = messages[0]["content"]
        seen["user"] = messages[1]["content"]
        if isinstance(answer, Exception):
            raise answer
        return answer, "test:model"

    monkeypatch.setattr(llm_guard, "generate", fake_generate)
    return seen


def test_read_it_for_me_posts_the_verdict_and_sees_only_this_letter(paths, box, monkeypatch):
    seen = _stub_model(
        monkeypatch,
        "Genuine client mail — it quotes our invoice number.\n"
        "It wants the corrected total.\nNext: reply with the fix.",
    )
    job = scheduled(paths)
    ch = FakeChannel()
    press(ch, _find(tg.outbox_keyboard(job, "scheduled"), "🧠"))

    sent = ch.sent()
    assert len(sent) == 1
    assert sent[0]["text"].startswith("🧠 Re: hi\n\n")
    assert "Genuine client mail" in sent[0]["text"]
    assert ch.answers()[0] == "Read it above."
    assert seen["mode"] == "chat"
    assert "From: box@gmail.com" in seen["user"] and "Hello Ann, thanks." in seen["user"]
    assert "phishing" in seen["system"]


def test_reply_in_a_tone_drafts_the_body_and_sends_nothing(paths, box, monkeypatch):
    seen = _stub_model(monkeypatch, "Dear Ann,\n\nNo, and here is why.\n\n— Studio")
    job = scheduled(paths)
    ch = FakeChannel()
    press(ch, _find(tg.outbox_keyboard(job, "scheduled"), "Reply · firm"))

    sent = ch.sent()
    assert len(sent) == 1
    assert sent[0]["text"] == (
        "✍️ Draft reply · firm\n\nDear Ann,\n\nNo, and here is why.\n\n— Studio"
    )
    assert "Firm and unambiguous" in seen["system"]
    assert ch.answers()[0] == "Draft above — nothing is sent until you send it."
    assert ob.require(job["job_id"])["state"] == ob.SCHEDULED


def test_a_model_outage_is_a_sentence_not_a_crash(paths, box, monkeypatch):
    _stub_model(monkeypatch, RuntimeError("ollama is not running"))
    ch = FakeChannel()
    press(ch, _find(tg.outbox_keyboard(scheduled(paths), "scheduled"), "🧠"))

    assert "The model did not answer: ollama is not running" in ch.sent()[0]["text"]
    assert "Read it above." == ch.answers()[0]


def test_the_space_decides_whether_the_letter_may_leave_the_machine(paths, box, monkeypatch):
    import navig.config

    from navig_email import llm_guard

    class _Install:
        """The install-wide `mailroom.ai` block a job without a space falls back to."""

        def get(self, key):
            assert key == "mailroom"
            return {"ai": {"model": "xai:grok-3-mini", "allow_cloud": False}}

    monkeypatch.setattr(navig.config, "ConfigManager", _Install)

    seen: dict = {}

    def fake_generate(messages, *, mode="summarize", model=None, allow_cloud=False, **_kwargs):
        seen.update(mode=mode, model=model, allow_cloud=allow_cloud)
        return "fine", "test:model"

    monkeypatch.setattr(llm_guard, "generate", fake_generate)

    # A job with no space root obeys the install block: pinned model, still local-only.
    job = dict(scheduled(paths), space_root="")
    ch = FakeChannel()
    press(ch, _find(tg.outbox_keyboard(job, "scheduled"), "🧠"))
    assert seen == {"mode": "chat", "model": "xai:grok-3-mini", "allow_cloud": False}

    # A space that says otherwise wins.
    (paths.space_root / ".navig" / "config.yaml").write_text(
        "mailroom: {ai: {model: 'ollama:qwen2.5:7b', allow_cloud: true}}\n", encoding="utf-8")
    press(ch, _find(tg.outbox_keyboard(scheduled(paths), "scheduled"), "🧠"))
    assert seen["allow_cloud"] is True and seen["model"] == "ollama:qwen2.5:7b"

    # `navig config set … false` stores the string "false", which must not open the gate.
    (paths.space_root / ".navig" / "config.yaml").write_text(
        "mailroom: {ai: {allow_cloud: 'false'}}\n", encoding="utf-8")
    press(ch, _find(tg.outbox_keyboard(scheduled(paths), "scheduled"), "🧠"))
    assert seen["allow_cloud"] is False
