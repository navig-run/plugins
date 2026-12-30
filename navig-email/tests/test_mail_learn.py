"""Unknown email formats are learned from one email; later ones need no AI. All mails are invented."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from navig_email import event, learn, llm_guard, notice, priority

PATHS = SimpleNamespace(ai_learn=True, ai_model="", ai_allow_cloud=True, config={})


def parcel(name: str, city: str, number: str) -> dict:
    return {"id": number, "from": "Paketdienst <noreply@paket.example>", "subject": "Ihr Paket ist unterwegs",
            "body": f"Guten Tag {name}, Ihre Sendung wurde heute verschickt. Zielort: {city} Sendungsnummer: "
                    f"DE{number}X Verfolgen: https://paket.example/t/{number}",
            "date": "2026-12-24T09:57:00+00:00", "automated": True, "mailbox": "box@example.com"}


FIRST, SECOND, THIRD = parcel("Sam", "Musterstadt", "123456789"), parcel("Sam", "Beispielheim", "987654321"), parcel(
    "Alexandra", "Neudorf", "555444333")
ANSWER = {"headline": "Parcel is on its way", "category": "delivery", "proof": "Ihre Sendung wurde heute verschickt",
          "facts": [{"type": "place", "value": "Musterstadt"}, {"type": "item", "value": "DE123456789X"},
                    {"type": "amount", "value": "49 EUR"}]}


@pytest.fixture
def ai(monkeypatch):
    """A fake model: replies with ``ai.answer`` and records what it was sent."""
    fake = SimpleNamespace(answer=ANSWER, sent=[])

    def generate(messages, **kwargs):
        fake.sent.append((messages, kwargs))
        if isinstance(fake.answer, Exception):
            raise fake.answer
        return json.dumps(fake.answer, ensure_ascii=False), None

    monkeypatch.setattr(llm_guard, "generate", generate)
    return fake


def show(mail: dict, paths=PATHS) -> str:
    item = dict(mail)
    asyncio.run(learn.enrich([item], paths=paths))
    return notice.render([item])[0]


def test_the_first_email_teaches_the_format_and_the_next_needs_no_ai(ai):
    first, second = show(FIRST), show(SECOND)

    assert first.startswith("📦 <b>Paketdienst (paket.example): Parcel is on its way</b>\n📎 DE123456789X · 📍 Musterstadt · 🕒 ")
    assert "📎 DE987654321X · 📍 Beispielheim" in second and "Musterstadt" not in second
    assert "49 EUR" not in first  # the email never said that
    assert len(ai.sent) == 1
    prompt, body = (m["content"] for m in ai.sent[0][0])
    assert "in English" in prompt and "https://" not in body
    assert ai.sent[0][1]["allow_cloud"] is True


def test_the_same_subject_for_another_event_is_not_shown_as_the_learned_one(ai):
    show(FIRST)
    ai.answer = {"headline": "Parcel is delayed", "category": "problem", "proof": "verspätet sich", "facts": []}
    late = show({**FIRST, "body": "Guten Tag Sam, Ihre Sendung verspätet sich um einen Tag."})
    assert "Parcel is delayed" in late and "on its way" not in late
    assert len(ai.sent) == 2


def test_words_that_vary_around_a_fact_are_dropped_from_the_format(ai):
    def mail(name, city):
        return {**FIRST, "body": f"Sendung verschickt. Hallo {name} nach {city} Danke für Ihr Vertrauen"}

    for name, city in (("Sam", "Musterstadt"), ("Alexandra", "Neudorf")):
        ai.answer = {**ANSWER, "proof": "Sendung verschickt", "facts": [{"type": "place", "value": city}]}
        show(mail(name, city))
    assert "📍 Altburg" in show(mail("Mia", "Altburg"))
    assert len(ai.sent) == 2


@pytest.mark.parametrize(
    "answer",
    [
        {**ANSWER, "proof": "Ihr Konto wurde gesperrt"},  # not in the email
        {**ANSWER, "headline": "Call +33 6 12 34 56 78 now"},
        {**ANSWER, "headline": "Open evil.example to pay"},
        ["not an object"],
        llm_guard.CloudRefused("local only"),
        RuntimeError("model down"),
    ],
)
def test_a_bad_answer_or_a_refusal_leaves_the_ordinary_notification(ai, answer):
    ai.answer = answer
    text = show(FIRST)
    assert "Ihr Paket ist unterwegs" in text and "Guten Tag Sam" in text


def test_labels_and_repeated_sentences_are_not_facts(ai):
    ai.answer = {**ANSWER, "facts": [{"type": "person", "value": ANSWER["proof"]},
                                     {"type": "place", "value": "Zielort: Musterstadt"}]}
    assert "\n📍 Musterstadt · 🕒 " in show(FIRST)
    assert "\n📍 Beispielheim · 🕒 " in show(SECOND)
    assert len(ai.sent) == 1


def test_a_headline_true_for_one_email_only_is_not_reused(ai):
    ai.answer = {**ANSWER, "headline": "Parcel goes to Musterstadt"}
    show(FIRST)
    ai.answer = {**ANSWER, "headline": "Parcel is on its way", "facts": []}
    assert "Musterstadt" not in show(SECOND)
    assert len(ai.sent) == 2


def test_codes_people_and_switched_off_mailboxes_never_reach_the_ai(ai):
    code = {**FIRST, "subject": "482913 is your verification code", "body": "Enter 482913 to sign in."}
    person = {**FIRST, "from": "Mia <mia@example.com>", "automated": False}
    for mail in (code, person):
        show(mail)
    show(FIRST, SimpleNamespace(**{**vars(PATHS), "ai_learn": False}))
    assert ai.sent == []


def test_a_number_that_could_be_a_code_is_masked_before_the_ai_sees_it(ai):
    show({**FIRST, "body": "Postfach 7788 " + FIRST["body"] + " Wir fragen nie nach Ihrem verification code."})
    assert ai.sent and "7788" not in ai.sent[0][0][1]["content"]


def test_a_security_alert_in_another_language_becomes_an_event(ai):
    alert = {**FIRST, "from": "Bank <info@bank.example>", "subject": "Sicherheitswarnung zu Ihrem Konto",
             "body": "Ihr Limit wurde erhöht. Gerät: Pixel Ort: Musterstadt Nicht Sie?"}
    ai.answer = {"headline": "Card limit raised", "category": "security", "proof": "Ihr Limit wurde erhöht",
                 "facts": [{"type": "device", "value": "Pixel"}, {"type": "place", "value": "Musterstadt"}]}
    assert priority.classify(alert) == "security"
    text = show({**alert, "priority": "security"})
    assert text.startswith("🔐 <b>Bank (bank.example): Card limit raised</b>\n📱 Pixel · 📍 Musterstadt")
    assert "change your password" in text


@pytest.mark.parametrize("subject", ["Neue Anmeldung bei Ihrem Konto", "Nuevo inicio de sesión", "Nuovo accesso rilevato",
                                     "Nowe logowanie", "新しいログイン", "Новый вход в аккаунт"])
def test_a_sign_in_alert_is_recognised_without_ai(subject):
    mail = {**FIRST, "subject": subject, "body": "-"}
    assert priority.classify(mail) == "security" and event.read(mail)["kind"] == "signin"


def test_a_slow_model_and_the_daily_limit_do_not_hold_the_mail(monkeypatch, ai):
    monkeypatch.setattr(learn, "CALLS_PER_DAY", 0)
    assert "Ihr Paket ist unterwegs" in show(FIRST) and ai.sent == []

    monkeypatch.setattr(learn, "CALLS_PER_DAY", 5)
    monkeypatch.setattr(learn, "BUDGET_SECONDS", 2.2)
    monkeypatch.setattr(llm_guard, "generate", lambda *a, **k: time.sleep(6))
    started = time.monotonic()
    assert "Ihr Paket ist unterwegs" in show(FIRST)
    assert time.monotonic() - started < 5


def test_allow_cloud_false_written_by_the_cli_means_no(monkeypatch):
    from pathlib import Path

    from navig_email.space import MailroomPaths

    block = {"allow_cloud": "false", "learn": "false"}
    monkeypatch.setattr(MailroomPaths, "config", property(lambda self: {"mailroom": {"ai": block}}))
    paths = MailroomPaths(Path("."))
    assert not paths.ai_allow_cloud and not paths.ai_learn
    block.clear()
    assert not paths.ai_allow_cloud and paths.ai_learn
    block["allow_cloud"] = "true"
    assert paths.ai_allow_cloud
