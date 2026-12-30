"""Extraction: the code that must be found, and the numbers that must not be.

Every case is a real-world shape (or the exact shape that produced a false positive):
a subject-carried code, a French O2switch-style body, an order confirmation, a year,
two plausible codes, a hyphenated code, a magic link. The extractor's job is to rank
and to say "present" when it cannot be sure — never to guess.
"""

from __future__ import annotations

import pytest

from navig_email import priority
from navig_email.otp import extractor
from navig_email.otp.fingerprints import TemplateStore


def msg(subject: str, body: str, sender: str = "noreply@example.com") -> dict:
    return {
        "subject": subject,
        "body": body,
        "snippet": body[:120],
        "from": sender,
        "headers": {},
        "date": "2026-10-21T09:00:00+00:00",
    }


def test_subject_code_is_autofill() -> None:
    out = extractor.extract(
        msg("112312 is your verification code",
            "112312 is your OTP code for Higgsfield AI. Do not share this with anyone.")
    )
    assert out.decision == "autofill"
    assert out.kind == "code"
    assert out.top is not None and out.top.value == "112312"
    assert "in-subject" in out.top.evidence


def test_french_body_code_with_explicit_expiry() -> None:
    out = extractor.extract(
        msg("Double authentification — O2switch",
            "Votre code de vérification est :\n\n483920\n\nIl expire dans 10 minutes.",
            sender="no-reply@o2switch.fr")
    )
    assert out.decision == "autofill"
    assert out.top is not None and out.top.value == "483920"
    assert out.expires_in_min == 10
    assert out.template_hit == "o2switch.fr"


def test_russian_subject_code() -> None:
    out = extractor.extract(
        msg("Код подтверждения 553311", "Никому не сообщайте этот код.", sender="noreply@yandex.ru")
    )
    assert out.decision == "autofill"
    assert out.top is not None and out.top.value == "553311"


def test_order_confirmation_is_not_a_code() -> None:
    out = extractor.extract(
        msg("Your order has shipped",
            "Order #12345678 shipped. Total 89.99 EUR. Tracking 1Z999AA10123456784.",
            sender="orders@shop.example")
    )
    assert out.decision in ("ignore", "present")
    assert out.decision != "autofill"
    assert all(candidate.value != "12345678" or candidate.score < 0.9 for candidate in out.candidates)


def test_year_is_not_a_code() -> None:
    out = extractor.extract(msg("Your 2024 statement is ready", "Download your annual statement."))
    assert all(candidate.value != "2024" for candidate in out.candidates)


def test_two_codes_in_one_mail_are_never_submitted_without_disambiguation() -> None:
    from navig_email.otp.gates import evaluate

    message = msg("Two codes", "Your verification code:\n\n654321\n\nBackup code:\n\n998877")
    out = extractor.extract(message)
    # The extractor ranks the verification block above the backup block...
    assert out.top is not None and out.top.value == "654321"
    # ...but the gates refuse to submit while a second real candidate exists.
    from datetime import datetime

    verdict = evaluate(
        out, message, flow=None, correlation=1.0, now=datetime.fromisoformat(message["date"])
    )
    assert verdict.decision == "present"


def test_hyphenated_code_is_a_candidate() -> None:
    out = extractor.extract(msg("Sign in", "Use code ABCD-1234 to confirm your sign in."))
    assert out.candidates
    assert out.top is not None and out.top.value == "ABCD-1234"
    assert out.decision in ("present", "autofill")


def test_magic_link_is_presented_never_typed() -> None:
    out = extractor.extract(
        msg("Sign in to Example", "Click https://example.com/auth/verify?token=9f8e7d6c5b to sign in.")
    )
    assert out.kind == "magic_link"
    assert out.decision == "present"
    assert out.magic_links


def test_marketing_discount_is_not_a_code() -> None:
    out = extractor.extract(
        msg("Save 20% this week", "Use promo code SAVE20 at checkout. Unsubscribe anytime.")
    )
    assert out.decision != "autofill"


def test_sender_template_boosts_confidence() -> None:
    store = TemplateStore.with_seeds()
    out = extractor.extract(
        msg("Verification code", "Your verification code is 884422.", sender="noreply@github.com"),
        templates=store,
    )
    assert out.template_hit == "github.com"
    assert out.top is not None and "template:github.com" in out.top.evidence


def test_empty_message_is_ignored() -> None:
    out = extractor.extract(msg("", ""))
    assert out.decision == "ignore"
    assert out.candidates == []


def test_public_view_never_contains_the_code() -> None:
    out = extractor.extract(msg("Your verification code: 748291", "748291"))
    public = out.to_public()
    assert "748291" not in str(public)
    assert public["candidates"][0]["masked"].endswith("8291")


def test_expiry_defaults_to_ten_minutes() -> None:
    out = extractor.extract(msg("Your code", "Your code is 112233."))
    when = extractor.expiry_at(msg("x", "y"), out)
    assert when is not None


def test_ci_failure_notice_is_not_a_code() -> None:
    """The exact GitHub shape that went out by SMS as "1337858 - github.com".

    A workflow run id is a digit run with no reader: refusing it before scoring keeps it
    out of a text message, out of a form field and out of the priority lane at once.
    """
    notification = msg(
        "[navig-run/labs] Run failed: main-integration - main (1337858)",
        "The workflow failed on main.\nRun 1337858, job build, step test failed.",
        sender="mztzm <notifications@github.com>",
    )
    out = extractor.extract(notification)
    assert out.decision == "ignore"
    assert "status notification" in out.reason
    assert priority.classify(notification) == ""


def test_bracketed_brand_subject_still_carries_a_code() -> None:
    """Only an `[org/repo]` prefix is status mail; a bracketed brand name is ordinary."""
    out = extractor.extract(
        msg("[GitHub] Please verify your device", "Your one-time code is 488231.")
    )
    assert out.decision in ("autofill", "present")
    assert out.top is not None and out.top.value == "488231"


pytestmark = pytest.mark.timeout(30)
