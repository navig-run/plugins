"""One usable prompt per code mail, no instruction without a button, no codes or links in text."""

from __future__ import annotations

import asyncio

import pytest

from navig_email import notice, plugin, tg
from navig_email.otp import cards, service

from .test_otp_cards import _outcome, make_space


def _labels(keyboard):
    return [b["text"] for row in keyboard or [] for b in row]


@pytest.mark.parametrize("outcome,supported", [
    (dict(flow_id=""), True),
    (dict(), False),
])
def test_no_button_means_no_instruction(monkeypatch, outcome, supported):
    monkeypatch.setattr(plugin, "buttons_supported", lambda: supported)
    text, keyboard = cards.card(_outcome(**outcome))
    assert "Use it" not in text and not any("Use" in label for label in _labels(keyboard))


def test_a_closed_flow_offers_nothing_and_promises_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(plugin, "buttons_supported", lambda: True)
    space = make_space(tmp_path)
    with service.registry_for(space) as registry:
        flow = registry.open_flow("cloudflare.com")
        registry.record_outcome(flow.id, "dropped", reason="x", decision="present")
    text, keyboard = cards.card(_outcome(flow_id=flow.id), space=str(tmp_path))
    assert keyboard is None and "Use it" not in text


def test_an_open_flow_keeps_the_instruction_and_an_open_button(tmp_path, monkeypatch):
    monkeypatch.setattr(plugin, "buttons_supported", lambda: True)
    space = make_space(tmp_path)
    with service.registry_for(space) as registry:
        flow = registry.open_flow("cloudflare.com")
    outcome = _outcome(flow_id=flow.id, url="https://mail.google.com/mail/#all/1")
    text, keyboard = cards.card(outcome, space=str(tmp_path))
    assert "Use it to fill" in text
    assert _labels(keyboard) == ["✅ Use it", "🙈 Ignore", "Open mail"]


@pytest.mark.parametrize("reason", [
    "the sender did not authenticate",
    "sender domain imitates the expected domain",
    "the page is not the flow's target domain",
    "the message is outside the flow's window",
    "this code was already entered",
    "too many attempts for this flow",
])
def test_an_unused_code_is_explained_plainly(reason):
    text, _ = cards.card(_outcome(decision="refuse", masked="", reason=reason))
    assert "not used" in text and "refused" not in text.lower() and "🚫" not in text
    assert reason not in text


def _mail(**kw):
    base = {"id": "m1", "from": "Service <no-reply@example.com>", "mailbox": "box@example.com",
            "subject": "Your verification code is 482 913",
            "snippet": "Use 482-913 or sign in: https://example.com/login?token=abc",
            "url": "https://mail.google.com/mail/#all/m1"}
    base.update(kw)
    return base


@pytest.mark.parametrize("kind", ["otp", "recovery", "security", ""])
def test_sensitive_mail_has_no_reply_and_hides_only_the_card(monkeypatch, kind):
    monkeypatch.setattr("navig.core.i18n.current_language", lambda: "en")
    monkeypatch.setattr(plugin, "buttons_supported", lambda: True)
    monkeypatch.setattr(tg, "button", lambda text, action, args, **kw: {"text": text,
                                                                         "callback_data": action})
    item = _mail(priority=kind, code="482913" if kind == "otp" else "")
    if not kind:  # a rule matched the same kind of mail
        item.pop("priority")
    text, keyboard = notice.render([item])
    buttons = {b["text"]: b.get("callback_data") for row in keyboard for b in row}
    assert not any("Reply" in label for label in buttons)
    if kind in ("", "otp"):
        assert buttons["✓ Done"] == "em.close" and buttons["👁 Show code"] == tg.REVEAL
    else:  # shown as an event, with its own buttons
        assert buttons["✕ Close"] == "em.dismiss"
    assert "✉️ Open email" in buttons
    for secret in ("482 913", "482-913", "482913", "token=abc", "https://example.com"):
        assert secret not in text


def test_ordinary_mail_can_be_read_answered_and_archived(monkeypatch):
    monkeypatch.setattr(plugin, "buttons_supported", lambda: True)
    _text, keyboard = notice.render([_mail(subject="Lunch on Friday?", snippet="Are you in?")])
    assert {"📖 Read", "✍️ Reply", "🗄 Archive", "🔔 Filter"} <= set(_labels(keyboard))


@pytest.mark.parametrize("deletable", [True, False])
def test_it_was_me_deletes_the_card_and_leaves_the_email_alone(monkeypatch, deletable):
    calls = []

    async def api(method, payload):
        calls.append((method, payload))
        return deletable if method == "deleteMessage" else True

    class Channel:
        _api_call = staticmethod(api)

    from navig_email import account

    monkeypatch.setattr(account, "connector", lambda *a, **k: pytest.fail("mail touched"))
    query = {"message": {"message_id": 3, "chat": {"id": 1}, "reply_markup": {
        "inline_keyboard": [[{"text": "✓ It was me", "callback_data": "mr:x"}],
                            [{"text": "✉️ Open email", "url": "https://mail.example"}]]}}, "data": "mr:x"}
    answer = asyncio.run(tg._act(Channel(), query, "em.dismiss", {"msg": "m1"}, chat="1",
                                 store=None))
    assert answer == ""
    assert calls[0] == ("deleteMessage", {"chat_id": 1, "message_id": 3})
    # Past Telegram's 48 hours it is folded instead, with no buttons left.
    assert [m for m, _p in calls[1:]] == ([] if deletable else ["editMessageText"])
    if not deletable:
        assert calls[1][1]["reply_markup"] == {"inline_keyboard": []}


def test_a_digest_of_an_earlier_version_loses_only_the_pressed_row(monkeypatch):
    calls = []

    class Channel:
        async def _api_call(self, method, payload):
            calls.append((method, payload))
            return True

    rows = [[{"text": "Hide", "callback_data": "mr:x"}], [{"text": "Hide", "callback_data": "mr:y"}]]
    query = {"data": "mr:x", "message": {"message_id": 3, "chat": {"id": 1}, "reply_markup": {"inline_keyboard": rows}}}
    asyncio.run(tg._act(Channel(), query, "em.dismiss", {"msg": "m1"}, chat="1", store=None))
    assert [m for m, _p in calls] == ["editMessageReplyMarkup"]
    assert calls[0][1]["reply_markup"] == {"inline_keyboard": rows[1:]}


def test_the_lane_notice_gives_way_to_the_code_card_of_the_same_mail():
    items = [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]
    outcomes = [
        _outcome(flow_id="a" * 10, message_id="m1"),
        _outcome(flow_id="b" * 10, message_id="m2"),
        _outcome(decision="ignore", flow_id="c" * 10, message_id="m3"),
    ]
    assert [i["id"] for i in cards.without_carded(items, outcomes)] == ["m3"]


def test_two_mails_for_one_flow_keep_the_older_notice():
    items = [{"id": "m1"}, {"id": "m2"}]
    outcomes = [_outcome(message_id="m1"), _outcome(message_id="m2")]  # same flow
    assert [i["id"] for i in cards.without_carded(items, outcomes)] == ["m1"]


def test_analyse_records_which_mail_the_code_came_from(tmp_path):
    from .test_otp_cards import otp_mail

    space = make_space(tmp_path)
    with service.registry_for(space) as registry:
        flow = registry.open_flow("cloudflare.com")
    outcome = service.analyse(otp_mail(alias=flow.alias), paths=space)
    assert outcome.message_id == "abc123"
