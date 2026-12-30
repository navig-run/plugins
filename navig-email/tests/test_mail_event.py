"""A security email is shown as the event it reports, not as an excerpt of itself.

The four bodies have the layout of real alerts; names, places and addresses are made up.
"""

from __future__ import annotations

import os
import time

import pytest

from navig_email import event, notice, priority, tg

TIKTOK = {
    "id": "m1", "from": "TikTok <noreply@account.tiktok.com>",
    "subject": "Alerte de sécurité\u00a0: Nouvelle connexion détectée",
    "body": "TikTok Alerte de sécurité : Nouvelle connexion détectée Bonjour sam, Nous avons détecté une "
            "tentative de connexion à ton compte @sam.demo depuis un nouvel appareil ou un nouvel emplacement. "
            "Date/heure : 12/24 10:57 CET Lieu : \u2068Bretagne\u2069 Type d'appareil : \u2068iPhone19,7\u2069 "
            "Si tu es à l'origine de cette action Tu n'as rien à faire. https://evil.example/reset "
            "TikTok ne te demandera jamais ton code de vérification par e-mail. TikTok 5800 Example Pkwy, CA 90230",
    "date": "2026-12-24T09:57:00+00:00", "mailbox": "box@example.com", "identity": "Demo",
    "url": "https://mail.google.com/mail/#all/m1",
}
GOOGLE = {**TIKTOK, "from": "Google <no-reply@accounts.google.com>", "subject": "Security alert",
          "body": "[image: Google] A new sign-in on Apple iPhone box@example.com We noticed a new sign-in to "
                  "your Google Account on a Apple iPhone device. If this was you, you don't need to do anything."}
CLOUDFLARE = {**TIKTOK, "from": "Cloudflare <noreply@notify.cloudflare.com>",
              "subject": "[Alert] New login from a different IP address",
              "body": "Your account was accessed from a new IP address near Rennes, Bretagne If you recognize this "
                      "activity, no further action is required. Access details - Email: box@example.com - Time: "
                      "2026-11-27 18:40:57 UTC - IP address: 192.0.2.7 - Browser: Mozilla/5.0 (Windows NT 10.0; "
                      "Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Not you?"}
UNLISTED = {**TIKTOK, "from": "Shop <hello@shop.example>", "subject": "New login to your account",
            "body": "Hi Sam, a new sign-in to your account. Device: iPhone When: Dec 23, 2026, 1:40 PM If this "
                    "wasn't you, reset your password now: https://shop.example/reset"}


@pytest.fixture(autouse=True)
def _english(monkeypatch):
    monkeypatch.setattr("navig.core.i18n.current_language", lambda: "en")


@pytest.mark.parametrize(
    ("mail", "service", "account", "device", "place"),
    [
        (TIKTOK, "TikTok", "@sam.demo", "iPhone", "Bretagne"),
        (GOOGLE, "Google", "", "Apple iPhone", ""),
        (CLOUDFLARE, "Cloudflare", "", "Chrome, Windows", "Rennes, Bretagne"),
        (UNLISTED, "Shop (shop.example)", "", "iPhone", ""),
    ],
)
def test_the_facts_are_read_from_real_layouts(mail, service, account, device, place):
    found = event.read(mail)
    assert (found["kind"], found["service"], found["account"], found["device"], found["place"]) == (
        "signin", service, account, device, place)


def test_the_notification_says_what_happened_and_shows_no_code_or_link():
    (item,) = priority.lane_items([TIKTOK], paths=type("P", (), {"config": {}})(), account="box@example.com")
    text, _ = notice.render([item])

    assert item["priority"] == "security" and "code" not in item
    assert text.startswith("🔐 <b>TikTok: new sign-in · @sam.demo</b>\n📱 iPhone · 📍 Bretagne · 🕒 ")
    assert "nothing to do" in text and "box@example.com" in text
    for noise in ("message(s)", "🔑", "••", "Bonjour", "evil.example"):
        assert noise not in text


def test_the_buttons_never_lead_where_the_mail_says(monkeypatch):
    monkeypatch.setattr("navig_email.plugin.buttons_supported", lambda: True)
    monkeypatch.setattr(tg, "make", lambda action, args, **kw: f"mr:tok-{action}")
    rows = notice.buttons(TIKTOK)
    assert [b["text"] for row in rows for b in row] == ["✓ It was me", "🔒 Not me: check account", "✉️ Open email"]
    assert rows[0][0]["callback_data"] == "mr:tok-em.dismiss"
    assert rows[0][1]["url"] == "https://www.tiktok.com/setting"
    # A look-alike domain gets no official name and no button.
    fake = {**TIKTOK, "from": "TikTok <noreply@tiktok.com.evil.example>"}
    assert event.read(fake)["service"] == "TikTok (tiktok.com.evil.example)"
    assert len(notice.buttons(fake)[0]) == 1


def test_a_reset_request_is_not_announced_as_a_sign_in():
    text, _ = notice.render([{**GOOGLE, "subject": "Reset your password", "body": "Someone asked."}])
    assert "Google: password reset requested" in text and "ignore it" in text


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_the_time_is_local(monkeypatch):
    monkeypatch.setitem(os.environ, "TZ", "Europe/Paris")
    time.tzset()
    try:
        assert event.when("2026-12-24T09:57:00+00:00") == "24.12 10:57"
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize("lang", ["en", "fr", "ru"])
def test_every_language_has_every_string(lang):
    assert event._strings(lang).keys() == event._strings("en").keys()


@pytest.mark.parametrize(
    ("subject", "body", "kind"),
    [
        ("Password reset requested", "Your password has not changed. Ignore this if it wasn't you.", "reset"),
        ("Password reset", "We received a request to reset your password.", "reset"),
        ("Your password was changed", "If this wasn't you, request a password reset now.", "password"),
        ("Password changed", "Your password was changed today.", "password"),
    ],
)
def test_a_reset_that_was_only_asked_for_is_not_a_changed_password(subject, body, kind):
    mail = {**GOOGLE, "subject": subject, "body": body}
    assert event.read(mail)["kind"] == kind
    text, _ = notice.render([mail])
    assert ("has not changed" in text) == (kind == "reset")


@pytest.mark.parametrize(
    ("subject", "body", "kind"),
    [
        ("Two-factor authentication was disabled", "It was turned off on your account.", "two_factor"),
        ("2FA has been disabled", "", "two_factor"),
        ("Your account recovery phone was changed", "", "recovery"),
        ("Confirm your email", "Click to confirm.", "other"),
        ("Réinitialisation de votre mot de passe", "Cliquez ici.", "reset"),
        ("Votre mot de passe a été réinitialisé", "", "password"),
        ("Сброс пароля", "", "reset"),
        ("Пароль успешно изменён", "", "password"),
        ("Recover your account", "Unusual activity? Tell us.", "reset"),
        ("Reset your password", "Your password was changed today.", "password"),
    ],
)
def test_only_a_reset_request_says_the_password_has_not_changed(subject, body, kind):
    mail = {**GOOGLE, "subject": subject, "body": body, "priority": "recovery"}
    assert event.read(mail)["kind"] == kind
    text, _ = notice.render([mail])
    assert ("has not changed" in text) == (kind == "reset")
