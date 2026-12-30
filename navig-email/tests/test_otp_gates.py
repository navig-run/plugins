"""The zero-prompt gates — the deterministic floor under automatic submission.

The owner disabled human confirmation, so these tests are the safety argument: an
unauthenticated sender, a lookalike domain, a page that is not the flow's target, an
expired message, a reused code or an exhausted attempt ceiling must each stop an
automatic fill — and an unknown-but-honest sender must degrade to "present", never to
a refusal that hides a real code.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from navig_email.otp.extractor import Candidate, Extraction
from navig_email.otp.gates import (
    evaluate,
    lookalike,
    registrable_domain,
)


def flow_for(target: str = "o2switch.fr", *, started: datetime | None = None, senders: list[str] | None = None):
    moment = datetime.now(timezone.utc)
    return type("Flow", (), {
        "target_domain": target,
        "expected_senders": senders or [target],
        "started_at": started or (moment - timedelta(minutes=1)),
        "expires_at": moment + timedelta(minutes=10),
        "attempts": 0,
    })()


def msg(*, sender: str = "no-reply@o2switch.fr", auth: str = "dmarc=pass", when: datetime | None = None):
    moment = when or datetime.now(timezone.utc)
    return {
        "from": f"Service <{sender}>",
        "to": "me@cybesis.com",
        "subject": "Code de vérification",
        "body": "Votre code est :\n\n483920",
        "headers": {"authentication-results": f"mx.google.com; spf=pass smtp.mailfrom={sender}; {auth}"},
        "date": moment.isoformat(),
    }


def extraction(score: float = 1.0) -> Extraction:
    return Extraction(decision="autofill", kind="code",
                      candidates=[Candidate("483920", "digits", score)], reason="test")


def test_registrable_domain_handles_two_level_suffixes() -> None:
    assert registrable_domain("mail.google.co.uk") == "google.co.uk"
    assert registrable_domain("a.b.o2switch.fr") == "o2switch.fr"


def test_lookalike_detection() -> None:
    assert lookalike("o2sw1tch.fr", "o2switch.fr")  # edit distance 1
    assert lookalike("0nswitch.fr", "o2switch.fr")  # digit-for-letter
    assert lookalike("o2switch.com", "o2switch.fr")  # same label, swapped TLD
    assert not lookalike("o2switch.fr", "o2switch.fr")
    assert not lookalike("github.com", "o2switch.fr")


def test_authenticated_expected_sender_autofills() -> None:
    verdict = evaluate(extraction(), msg(), flow=flow_for(), correlation=1.0)
    assert verdict.decision == "autofill"
    assert verdict.submit is True


def test_dmarc_failure_refuses() -> None:
    verdict = evaluate(extraction(), msg(auth="dmarc=fail"), flow=flow_for(), correlation=1.0)
    assert verdict.decision == "refuse"
    assert "authenticat" in verdict.reason


def test_lookalike_sender_refuses() -> None:
    verdict = evaluate(extraction(), msg(sender="no-reply@o2sw1tch.fr"), flow=flow_for(), correlation=1.0)
    assert verdict.decision == "refuse"
    assert "imitat" in verdict.reason


def test_unexpected_but_honest_sender_presents() -> None:
    verdict = evaluate(extraction(), msg(sender="no-reply@mailer.example"), flow=flow_for(), correlation=0.75)
    assert verdict.decision == "present"
    assert "expects" in verdict.reason


def test_page_must_be_the_flow_target() -> None:
    verdict = evaluate(
        extraction(), msg(), flow=flow_for(), correlation=1.0, page_host="evil.example"
    )
    assert verdict.decision == "refuse"
    assert "page" in verdict.reason


def test_expired_message_refuses() -> None:
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    verdict = evaluate(extraction(), msg(when=old), flow=flow_for(), correlation=1.0)
    assert verdict.decision == "refuse"
    assert "window" in verdict.reason


def test_reused_code_refuses() -> None:
    from navig_email.flowreg import hash_code

    verdict = evaluate(
        extraction(), msg(), flow=flow_for(), correlation=1.0, used_code_hashes={hash_code("483920")}
    )
    assert verdict.decision == "refuse"
    assert "already" in verdict.reason


def test_attempt_ceiling_refuses() -> None:
    verdict = evaluate(extraction(), msg(), flow=flow_for(), correlation=1.0, attempts=3)
    assert verdict.decision == "refuse"
    assert "attempts" in verdict.reason


def test_no_alias_correlation_never_auto_submits() -> None:
    verdict = evaluate(extraction(), msg(), flow=flow_for(), correlation=0.75)
    assert verdict.decision == "autofill"
    assert verdict.submit is False


def test_weak_score_presents() -> None:
    verdict = evaluate(extraction(score=0.70), msg(), flow=flow_for(), correlation=1.0)
    assert verdict.decision == "present"


def test_two_candidates_present_even_with_alias_correlation() -> None:
    two = Extraction(decision="present", kind="code", candidates=[
        Candidate("111111", "digits", 0.98), Candidate("222222", "digits", 0.80),
    ])
    verdict = evaluate(two, msg(), flow=flow_for(), correlation=1.0)
    assert verdict.decision == "present"


def test_a_low_scoring_second_candidate_does_not_block() -> None:
    out = Extraction(decision="autofill", kind="code", candidates=[
        Candidate("111111", "digits", 1.0), Candidate("4404", "digits", 0.58),
    ])
    verdict = evaluate(out, msg(), flow=flow_for(), correlation=1.0)
    assert verdict.decision == "autofill"
    assert verdict.submit is True


def test_magic_link_is_never_typed() -> None:
    link = Extraction(decision="present", kind="magic_link", magic_links=["https://example.com/auth?t=1"])
    verdict = evaluate(link, msg(), flow=flow_for(), correlation=1.0)
    assert verdict.decision == "present"
    assert verdict.submit is False
