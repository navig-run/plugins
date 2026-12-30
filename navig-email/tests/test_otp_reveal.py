"""👁 Show code: a priority notice masks the code and reveals it only as a popup.

This is the form for a code that may not be written out (:mod:`navig_email.code_card` says when):
a sender that failed authentication, a chat that is not the operator's own, an older core. The
message carries the masked code, the button carries an opaque ``mr:`` token, and the press is answered with an alert — while the token's result and the
audit row record that a code was revealed, never the code.
"""

from __future__ import annotations

import asyncio
import json

from navig_email import notice, priority, tg
from navig_email.store import get_store

CODE = "482913"


class FakeChannel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def _api_call(self, method, payload):
        self.calls.append((method, payload))
        return {"ok": True}

    def answers(self) -> list[dict]:
        return [p for m, p in self.calls if m == "answerCallbackQuery"]


def _otp_mail() -> dict:
    return {
        "id": "m1",
        "thread_id": "t1",
        "from": "Example <noreply@example.com>",
        "subject": "Your login verification code",
        "body": f"Here is your verification code:\n{CODE}\nIt expires in 10 minutes.",
        "snippet": "Here is your verification code",
        "date": "2026-11-28T09:00:00+00:00",
    }


def _paths():
    class _P:
        config: dict = {}

    return _P()


def _reveal_button(rows) -> str:
    return next(b["callback_data"] for row in rows for b in row if b["text"] == "👁 Show code")


def test_the_lane_carries_the_extractors_code() -> None:
    (item,) = priority.lane_items([_otp_mail()], paths=_paths(), account="box@example.com")
    assert item["priority"] == "otp"
    assert item["code"] == CODE


def test_the_notice_masks_the_code_and_offers_a_reveal() -> None:
    (item,) = priority.lane_items([_otp_mail()], paths=_paths(), account="box@example.com")
    text, rows = notice.render([item])
    assert CODE not in text
    assert "••2913" in text
    assert rows, "a code must come with its reveal button"
    data = _reveal_button(rows)
    assert data.startswith(tg.PREFIX) and CODE not in json.dumps(rows)


def test_the_code_is_masked_in_the_subject_and_snippet_too() -> None:
    # The common real shape: the code is in the subject, and the snippet is the body.
    mail = {**_otp_mail(), "subject": f"{CODE} is your security code", "snippet": ""}
    (item,) = priority.lane_items([mail], paths=_paths(), account="box@example.com")
    assert item["code"] == CODE
    text, _ = notice.render([item])
    assert CODE not in text
    assert "••2913" in text


def test_the_press_answers_an_alert_and_records_no_code() -> None:
    (item,) = priority.lane_items([_otp_mail()], paths=_paths(), account="box@example.com")
    _, rows = notice.render([item])
    data = _reveal_button(rows)
    ch = FakeChannel()
    cq = {"id": "q", "data": data, "message": {"chat": {"id": 42}, "message_id": 1}, "from": {"id": 42}}
    asyncio.run(tg.handle(ch, cq, data))
    (ans,) = ch.answers()
    assert ans["text"] == f"🔑 {CODE}"
    assert ans.get("show_alert") is True
    assert not any(m == "sendMessage" for m, _ in ch.calls), "the code must never become a message"

    store = get_store()
    token = tg._resolve(data[len(tg.PREFIX):], store) or {}
    assert CODE not in str(token.get("result") or "")
    audit = [r for r in store.audit_rows() if r["action"] == f"telegram.{tg.REVEAL}"]
    assert audit and all(CODE not in json.dumps(dict(r), default=str) for r in audit)


def test_a_mail_without_a_code_gets_no_reveal() -> None:
    mail = {**_otp_mail(), "subject": "Password reset", "body": "Reset your password here.", "snippet": ""}
    items = priority.lane_items([mail], paths=_paths(), account="box@example.com")
    for item in items:
        assert not item.get("code")
        _, rows = notice.render([item])
        assert all(b["text"] != "👁 Show code" for row in (rows or []) for b in row)


def _press(data: str) -> list[dict]:
    ch = FakeChannel()
    cq = {"id": "q", "data": data, "message": {"chat": {"id": 42}, "message_id": 1}, "from": {"id": 42}}
    asyncio.run(tg.handle(ch, cq, data))
    return ch.answers()


def test_an_expired_code_is_wiped_and_says_so() -> None:
    from datetime import timedelta

    data = tg.make(tg.REVEAL, {"code": CODE}, ttl=timedelta(seconds=-1))
    store = get_store()
    assert tg.purge_expired(store) == 0, "a just-expired token is kept so a late press says why"
    row = tg._resolve(data[len(tg.PREFIX):], store) or {}
    assert row and CODE not in str(row.get("args_json")), "an expired one-time code must not stay on disk"
    (ans,) = _press(data)
    assert CODE not in ans["text"] and "30 minutes" in ans["text"]


def test_a_late_press_says_expired_until_the_token_is_a_month_old() -> None:
    from datetime import timedelta

    recent = tg.make("em.hide", {"item": "x"}, ttl=timedelta(days=-2))
    ancient = tg.make("em.hide", {"item": "y"}, ttl=-(tg.TOMBSTONE + timedelta(days=1)))
    assert tg.purge_expired() == 1
    assert "expired" in _press(recent)[0]["text"]
    assert "no longer valid" in _press(ancient)[0]["text"]
