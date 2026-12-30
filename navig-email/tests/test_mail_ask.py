"""An email that asks for something arrives as that task, and can be handled from its card.

The bodies have the layout of real mail; people, addresses and amounts are made up.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from navig_email import ask, filters, learn, message_actions as mail, notice, tg, watch
from navig_email.store import get_store

URSSAF = {
    "id": "m1", "thread_id": "t1", "from": "L'URSSAF vous informe <teledep@declaration.urssaf.fr>",
    "subject": "Rappel : Votre déclaration accessible en ligne",
    "body": "Bonjour,\n\nVous êtes auto-entrepreneur, nous vous rappelons que vous avez l'obligation de déclarer pour "
            "Novembre 2026 votre chiffre d'affaires, même lorsque ce montant est nul. Si votre chiffre d'affaires est "
            "supérieur à zéro, vous devez également payer les cotisations correspondantes.\n\nNous vous invitons à "
            "vous connecter à votre service en ligne avant le 31/12/2026 23:59.\n\nVous ne devez pas répondre à ce "
            "message qui est généré automatiquement.",
    "date": "2026-12-28T16:23:00+00:00", "mailbox": "box@example.com", "identity": "private", "auth": "pass",
    "url": "https://mail.google.com/mail/#all/t1",
}


def _language(monkeypatch, code):
    monkeypatch.setattr("navig.core.i18n.current_language", lambda: code)


@pytest.mark.parametrize(("code", "head", "due"), [
    ("en", "URSSAF: declare your turnover for November 2026", "Due 31.12.2026 23:59"),
    ("fr", "URSSAF : déclarez votre chiffre d'affaires pour novembre 2026", "Avant le 31.12.2026 23:59"),
    ("ru", "URSSAF: задекларируйте оборот за ноябрь 2026", "До 31.12.2026 23:59"),
])
def test_the_notice_says_what_to_do_and_by_when_in_the_operators_language(monkeypatch, code, head, due):
    _language(monkeypatch, code)
    text, _ = notice.render([URSSAF])
    assert text.startswith(f"📌 <b>{head}")
    assert due in text
    assert "vous avez l'obligation de déclarer" in text, "the email's own words, in its own language"
    assert "Courrier électronique" not in text and "⚠️" not in text


@pytest.mark.parametrize(("body", "kind", "due"), [
    ("Please pay the invoice by January 15, 2027.", "pay", "2027-01-15"),
    ("You must sign the lease no later than 2027-02-01 18:30.", "sign", "2027-02-01"),
    ("Вам необходимо оплатить счёт до 15 января 2027.", "pay", "2027-01-15"),
    ("Veuillez renouveler votre carte avant le 3 mars.", "renew", "2027-03-03"),
    ("Veuillez nous envoyer les documents au plus tard le 05/02/2027.", "send", "2027-02-05"),
    ("Merci de nous envoyer les documents avant le 05/02/2027.", "send", "2027-02-05"),
    ("Please pay online. Due date: 15 January 2027.", "pay", "2027-01-15"),
    ("You need to answer the survey before 12 January 2027.", "other", "2027-01-12"),
])
def test_other_requests_and_languages(body, kind, due):
    found = ask.read({**URSSAF, "from": "Office <a@office.example>", "subject": "Hello", "body": body})
    assert (found["kind"], found["due"]) == (kind, due)


@pytest.mark.parametrize("body", [
    "Your order was shipped on 28/12/2026.",
    "Thanks for lunch, see you before 31/12/2026!",
    "You should see our new collection.",
    "Please ignore this message.",
    "Your trial payment options are described online.",
    "Merci de votre confiance. Votre contrat est valable jusqu'au 31/12/2027, vous pouvez signer en ligne.",
    "Please pay by Friday. Our offices are closed until 2 January.",
    "Vous n'avez rien à payer avant le 15/01/2027. Veuillez conserver ce message.",
    "No need to sign anything before 3 May 2027. Please keep this email.",
])
def test_ordinary_mail_is_not_turned_into_a_task(body):
    assert ask.read({**URSSAF, "subject": "Hello", "body": body}) is None


def test_a_promotion_is_never_a_task():
    offer = {**URSSAF, "body": "You must order before 31/12/2026 to save 50%."}
    assert ask.read(offer) and ask.read({**offer, "promotion": True}) is None


def test_a_date_that_reads_two_ways_is_left_out():
    english = "Please pay the invoice by {}."
    assert ask.read({**URSSAF, "subject": "Bill", "body": english.format("04/05/2027")}) is None
    assert ask.read({**URSSAF, "subject": "Bill", "body": english.format("04/25/2027")})["due"] == "2027-04-25"


def test_a_forged_request_is_marked_and_gets_no_official_name(monkeypatch):
    monkeypatch.setattr("navig_email.plugin.buttons_supported", lambda: True)
    forged = {**URSSAF, "from": "URSSAF <x@urssaf.fr.evil.example>", "auth": "none"}
    text, rows = notice.render([forged])
    assert "could not be verified" in text and "urssaf.fr.evil.example" in text.splitlines()[0]
    assert "autoentrepreneur" not in str(rows)


def test_the_rule_note_is_not_shown():
    text, _ = notice.render([{**URSSAF, "body": "Hello there", "rule": 'Échéances (miroir de .navig/x.yaml "#e")'}])
    assert "Échéances" in text and "miroir" not in text


def test_the_ai_is_asked_about_self_declared_automatic_mail_only():
    plain = {**URSSAF, "subject": "News", "automated": False}
    assert learn._wanted({**plain, "body": "Your file moved on. Do not reply to this email."})
    assert not learn._wanted({**plain, "body": "Are you free on Friday?"})
    assert not learn._wanted(URSSAF), "the task is already known without AI"


# ── the card's buttons ──────────────────────────────────────────────────────


class Chat:
    """A Telegram channel that keeps the one card it was asked to edit."""

    def __init__(self, text, rows):
        self.card = {"message_id": 7, "chat": {"id": 1, "type": "private"}, "text": text,
                     "entities": [{"type": "bold", "offset": 0, "length": 3}], "reply_markup": {"inline_keyboard": rows}}
        self.calls, self.said = [], []

    async def _api_call(self, method, payload):
        self.calls.append((method, payload))
        if method == "answerCallbackQuery":
            self.said.append(payload["text"])
        elif method.startswith("editMessage"):
            self.card = {**self.card, **{k: v for k, v in payload.items() if k in ("text", "entities", "reply_markup")}}
        return {"ok": True}

    @property
    def rows(self):
        return self.card["reply_markup"]["inline_keyboard"]

    def labels(self):
        return [b["text"] for row in self.rows for b in row]

    def press(self, label):
        data = next(b["callback_data"] for row in self.rows for b in row if label in b["text"])
        query = {"id": "q", "data": data, "from": {"id": 1}, "message": dict(self.card)}
        asyncio.run(tg.handle(self, query, data))


class Box:
    def __init__(self, item):
        self.changes = []
        self.resource = SimpleNamespace(id="m1", title=item["subject"], preview="", url=item["url"],
                                        timestamp=item["date"], metadata={"from": item["from"], "to": "", "body": item["body"]})

    async def fetch(self, _mid):
        return self.resource

    async def modify_message(self, _mid, *, add=None, remove=None):
        self.changes.append((add, remove))
        return SimpleNamespace(success=True, error="")


def _card(monkeypatch, item=URSSAF, calendar=False):
    box = Box(item)

    async def connector(_account=None):
        return box

    monkeypatch.setattr("navig_email.account.connector", connector)
    monkeypatch.setattr("navig_email.plugin.buttons_supported", lambda: True)
    monkeypatch.setattr(mail, "calendar_ready", lambda: calendar)
    _text, rows = notice.render([item])
    return Chat("the notice", rows), box


def test_the_whole_email_opens_in_the_card_and_back_restores_it(monkeypatch):
    long = {**URSSAF, "body": URSSAF["body"] + "\n\n" + "mot <b> " * 900 + "FIN"}
    chat, _box = _card(monkeypatch, long)
    before = dict(chat.card)
    chat.press("Read")
    assert "Si votre chiffre d'affaires" in chat.card["text"] and "1/3" in chat.card["text"]
    assert "mot &lt;b&gt;" in chat.card["text"]
    chat.press("▶")
    chat.press("▶")
    assert chat.card["text"].endswith("FIN") and "▶" not in chat.labels()
    chat.press("Back")
    assert {k: chat.card[k] for k in ("text", "entities", "reply_markup")} == {
        k: before[k] for k in ("text", "entities", "reply_markup")}
    assert not any(method == "sendMessage" for method, _ in chat.calls), "one card, no copies"


def test_mail_nobody_reads_has_no_reply_button_and_offers_the_official_site(monkeypatch):
    chat, _box = _card(monkeypatch)
    assert not any("Reply" in label for label in chat.labels())
    assert "https://www.autoentrepreneur.urssaf.fr/" in str(chat.rows)


def test_archive_shows_its_own_undo(monkeypatch):
    chat, box = _card(monkeypatch)
    chat.press("Archive")
    assert any("Back to inbox" in label for label in chat.labels())
    chat.press("Back to inbox")
    assert box.changes == [(None, ["INBOX"]), (["INBOX"], None)]
    assert any("Archive" in label for label in chat.labels())


def test_the_filter_is_chosen_on_the_card(monkeypatch):
    chat, _box = _card(monkeypatch)
    before = chat.labels()
    chat.press("Filter")
    assert "🔕 No notifications" in chat.labels()
    chat.press("Only in NAVIG OS")
    assert filters.mode(URSSAF["from"]) == filters.FEED and chat.labels() == before
    assert "teledep@declaration.urssaf.fr" in chat.said[-1]


def test_the_kept_card_text_is_wiped_when_back_expires(monkeypatch):
    from datetime import timedelta

    token = tg.make(tg.BACK, {"text": "private words"}, ttl=timedelta(days=-1))
    tg.purge_expired()
    assert get_store()._read_one("SELECT args_json FROM cb_tokens WHERE token = ?", (token[3:],))[0] == "{}"


@pytest.fixture
def calendar(monkeypatch):
    agenda = pytest.importorskip("navig_calendar.agenda")
    from navig_calendar import store

    store.reset_store()
    monkeypatch.setattr("navig_calendar.identity._operator_id", lambda: 1)
    yield agenda
    store.reset_store()


def test_the_deadline_goes_to_the_calendar_once(monkeypatch, calendar):
    from datetime import date

    chat, _box = _card(monkeypatch, calendar=True)
    chat.press("To calendar")
    assert "31.12.2026" in chat.said[-1]
    chat.press("In calendar")
    (entry,) = calendar.day("owner", date(2026, 12, 31))
    assert entry["all_day"] and entry["title"].startswith("URSSAF: declare your turnover")
    assert "23:59" in entry["description"]


def test_another_day_moves_the_same_entry(monkeypatch, calendar):
    from datetime import date

    _card(monkeypatch, calendar=True)
    asyncio.run(mail.add_to_calendar("m1", "", "owner"))
    assert asyncio.run(mail.add_to_calendar("m1", "", "owner", "2026-12-30")) == "2026-12-30"
    assert calendar.day("owner", date(2026, 12, 31)) == [] and len(calendar.day("owner", date(2026, 12, 30))) == 1


def test_only_the_owner_writes_to_the_calendar(monkeypatch, calendar):
    from datetime import date

    chat, _box = _card(monkeypatch, calendar=True)
    monkeypatch.setattr("navig_calendar.identity._operator_id", lambda: 99)
    chat.press("To calendar")
    assert "owner" in chat.said[-1] and calendar.day("owner", date(2026, 12, 31)) == []


# ── the sender's filter in the watch ────────────────────────────────────────


def test_a_filtered_sender_is_quiet_or_silent_but_security_mail_is_not():
    loud, quiet, off = ({**URSSAF, "id": n, "from": f"{n}@x.example"} for n in ("a", "b", "c"))
    filters.set_mode("b@x.example", filters.FEED)
    filters.set_mode("c@x.example", filters.OFF)
    alert = {**off, "id": "d", "subject": "Security alert: new sign-in", "body": "New sign-in"}
    got = [([i["id"] for i in batch], only) for batch, only in watch._batches([loud, loud, quiet, off, alert])]
    assert got == [(["a"], False), (["d"], False), (["b"], True)]


def test_many_emails_stay_one_digest():
    many = [{**URSSAF, "id": str(n)} for n in range(notice.MAX_BLOCKS + 1)]
    assert [len(batch) for batch, _only in watch._batches(many)] == [notice.MAX_BLOCKS + 1]
    assert [len(batch) for batch, _only in watch._batches(many[:2])] == [1, 1]


def test_feed_only_records_and_sends_nothing(monkeypatch):
    import navig.messaging.notify_operator as no
    from navig.notify import feed
    from navig_email import notify_compat

    rows = []
    monkeypatch.setattr(no, "notify_operator", lambda *a, **k: pytest.fail("sent"))
    monkeypatch.setattr(feed, "append", lambda kind, title, body, **kw: rows.append((title, kw)) or {"id": "f1"})
    assert notify_compat.feed_only("<b>Hi</b>\nthere", kind="mail_priority", actions=[{"id": "a"}])
    assert rows[0][0] == "Hi" and rows[0][1]["data"] == {"actions": [{"id": "a"}]}


def test_a_headline_from_the_ai_keeps_the_deadline():
    learned = {"headline": "Reply requested", "category": "info", "facts": []}
    text, _ = notice.render([{**URSSAF, "body": "Please reply before 2 January 2027.", "learned": learned}])
    assert "Reply requested" in text and "02.01.2027" in text


def test_a_very_long_email_says_where_the_rest_is(monkeypatch):
    chat, _box = _card(monkeypatch, {**URSSAF, "body": "mot " * 8000})
    chat.press("Read")
    while "▶" in chat.labels():
        chat.press("▶")
    assert "in the mailbox" in chat.card["text"]


def test_one_card_that_breaks_does_not_stop_the_pass(monkeypatch):
    from navig_email import actions, notify_compat

    monkeypatch.setattr(notify_compat, "record", lambda *a, **k: (_ for _ in ()).throw(OSError("locked")))
    assert watch._deliver([URSSAF], True, actions.Outcome(), "") is False
