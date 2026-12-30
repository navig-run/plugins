"""A one-time code is shown as the code, and leaves the chat when it stops working."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from navig_email import code_card, priority
from navig_email.store import get_store

CODE = "482913"


def _mail(**kw) -> dict:
    return {
        "id": "m1", "thread_id": "t1", "from": "otp@authentification.impots.gouv.fr",
        "subject": "impots.gouv.fr - Code de sécurité",
        "body": f"Bonjour, Votre code de sécurité est le suivant : {CODE}. Il est valable 30 minutes.",
        "date": datetime.now(timezone.utc).isoformat(), "url": "https://mail.example/m1", **kw,
    }


def _announce(mail: dict) -> list[str]:
    paths = type("P", (), {"config": {}})()
    handled: list[str] = []
    asyncio.run(priority.deliver(priority.lane_items([mail], paths=paths, account="box@example.com"), handled=handled))
    return handled


def _rows() -> list[dict]:
    from navig.notify import feed

    return feed.list_items()


def _later(monkeypatch, **delta) -> None:
    monkeypatch.setattr(code_card, "_now", lambda: datetime.now(timezone.utc) + timedelta(**delta))


def test_telegram_shows_the_code_and_every_other_place_only_its_end(telegram):
    assert _announce(_mail()) == ["m1"]
    (card,) = telegram.chat.values()
    assert card["text"].startswith(f"🔑 <b>Impôts</b> · <code>{CODE}</code>\n⏳ Valid until ")
    assert "Bonjour" not in card["text"]
    copy, done = card["rows"][0]
    assert copy["copy_text"] == {"text": CODE} and done["text"] == "✓ Done"
    (row,) = _rows()
    assert "••2913" in row["title"] and CODE not in json.dumps(row)
    assert CODE not in "".join(str(tuple(r)) for r in get_store()._read_all("SELECT * FROM cb_tokens"))


def test_the_message_goes_when_the_code_runs_out(telegram, monkeypatch):
    _announce(_mail())
    _later(monkeypatch, minutes=25)
    assert code_card.expire() == 0 and telegram.chat
    _later(monkeypatch, minutes=31)
    assert code_card.expire() == 1 and not telegram.chat
    assert _rows()[0]["read"] and code_card.expire() == 0


def test_a_message_that_could_not_be_deleted_is_tried_again(telegram, monkeypatch):
    from navig.notify import telegram_routes

    _announce(_mail())
    _later(monkeypatch, minutes=31)
    monkeypatch.setattr(telegram_routes, "_call", lambda *a: {"ok": False, "description": "Too Many Requests"})
    assert code_card.expire() == 0
    monkeypatch.setattr(telegram_routes, "_call", telegram.call)
    assert code_card.expire() == 1 and not telegram.chat


def test_a_code_from_a_sender_that_failed_authentication_stays_masked(telegram):
    _announce(_mail(headers={"Authentication-Results": "mx; dkim=fail; spf=fail"}))
    (card,) = telegram.chat.values()
    assert CODE not in json.dumps(card) and "could not be verified" in card["text"]
    assert card["rows"][0][0]["text"] == "👁 Show code"


@pytest.mark.parametrize("chat", ["-100200300", "@channel", None])
def test_a_code_is_only_written_in_the_operators_own_chat(telegram, monkeypatch, chat):
    monkeypatch.setattr("navig.messaging.notify_operator.resolve_operator_chat_id", lambda: chat)
    assert not code_card.may_show({"code": CODE})


def test_a_late_mail_says_the_code_may_have_run_out(telegram):
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    _announce(_mail(date=old.isoformat()))
    assert "may have run out" in telegram.cards[0] and code_card.expire() == 0, "still shown for a while"


def test_a_sign_in_link_is_named_but_never_shown(telegram):
    text = code_card.text({"from": "Shop <a@shop.example>", "code": "", "body": "https://shop.example/login?t=1"}, full=True)
    assert "sign-in link" in text and "https://" not in text


def test_a_login_waiting_for_the_code_shows_it_too_and_a_refused_one_does_not(telegram):
    from navig_email.otp import cards

    from .test_otp_cards import _outcome

    outcome = _outcome(flow_id="f1")
    outcome.code = CODE
    outcome.masked = "••2913"
    assert cards.send([outcome]) == 1
    assert CODE in telegram.cards[-1] and CODE not in json.dumps(_rows())
    refused = _outcome(flow_id="f2", decision="refuse", reason="the sender did not authenticate")
    refused.code = CODE
    cards.send([refused])
    assert CODE not in telegram.cards[-1]
