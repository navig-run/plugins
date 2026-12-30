"""One-time codes reach the operator as a card, not as a line nobody reads.

The operationally important part is not the markup: it is that a code the gate would not
enter on its own is still *reachable* (stored, listed, offered) while a refusal says why it
was refused instead of looking like silence.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import yaml

from navig_email import tg
from navig_email.otp import cards, service
from navig_email.space import MailroomPaths


def make_space(tmp_path, *, alias_domain: str = "cybesis.com") -> MailroomPaths:
    (tmp_path / ".navig").mkdir()
    (tmp_path / "mailroom").mkdir()
    (tmp_path / ".navig" / "config.yaml").write_text(
        yaml.safe_dump({"mailroom": {"otp": {"enabled": True, "alias_domain": alias_domain}}}),
        encoding="utf-8",
    )
    return MailroomPaths(tmp_path)


def otp_mail(*, alias: str, sender: str = "no-reply@o2switch.fr", auth: str = "dmarc=pass") -> dict:
    return {
        "id": "abc123",
        "from": f"O2switch <{sender}>",
        "to": f"Client <{alias}>",
        "subject": "Code de vérification",
        "body": "Votre code de vérification est :\n\n483920\n\nIl expire dans 10 minutes.",
        "snippet": "Votre code de vérification est",
        "headers": {
            "authentication-results": (
                f"mx.google.com; spf=pass smtp.mailfrom={sender}; dkim=pass header.d={sender}; {auth}"
            )
        },
        "date": datetime.now(timezone.utc).isoformat(),
        "labels": ["INBOX"],
    }


def _outcome(**kw) -> service.OtpOutcome:
    base = dict(
        decision="present",
        reason="sender domain is not one this flow expects",
        flow_id="f" * 10,
        alias="nav-abc12345@cybesis.com",
        masked="••••3920",
        sender_domain="cloudflare.com",
        target_domain="cloudflare.com",
    )
    base.update(kw)
    return service.OtpOutcome(**base)


# --------------------------------------------------------------------------- the cards


def test_a_held_code_gets_its_own_card_with_the_masked_code() -> None:
    sent: list[tuple[str, object]] = []

    def notify(text: str, keyboard=None):  # noqa: ANN001 - mirrors notify_operator
        sent.append((text, keyboard))
        return True

    count = cards.send([_outcome()], notify=notify)
    assert count == 1
    text, _keyboard = sent[0]
    assert "••••3920" in text
    assert "cloudflare.com" in text
    assert "held" in text


def test_a_refusal_card_says_why_and_offers_no_use_button() -> None:
    sent: list[tuple[str, object]] = []

    def notify(text: str, keyboard=None):  # noqa: ANN001
        sent.append((text, keyboard))
        return True

    outcome = _outcome(decision="refuse", masked="", reason="the sender failed authentication")
    assert cards.send([outcome], notify=notify) == 1
    text, keyboard = sent[0]
    assert "not used" in text
    assert "failed authentication" in text
    labels = [b["text"] for row in (keyboard or []) for b in row]
    assert not any("Use" in label for label in labels)


def test_an_ignored_message_gets_no_card() -> None:
    sent: list[str] = []
    assert cards.send([_outcome(decision="ignore")], notify=lambda text, keyboard=None: sent.append(text) or True) == 0
    assert sent == []


def test_a_code_button_is_single_use_and_short_lived() -> None:
    assert {"otp.use", "otp.drop"} <= tg.SINGLE_USE
    data = tg.make("otp.use", {"flow": "f" * 10}, store=None)
    assert data.startswith(tg.PREFIX)


# ------------------------------------------------------------------ the flow registry


def test_a_held_flow_is_listed_and_kept_out_of_the_correlation_set(tmp_path) -> None:
    space = make_space(tmp_path)
    with service.registry_for(space) as registry:
        flow = registry.open_flow("cloudflare.com")
        registry.record_outcome(flow.id, "held", reason="sender domain is not one this flow expects", decision="present")
        waiting = [f.id for f in registry.waiting_flows()]
        active = [f.id for f in registry.active_flows()]
        stored = registry.flow(flow.id)
    assert flow.id in waiting
    assert flow.id not in active
    assert stored is not None and stored.decision == "present"


def test_a_refusal_is_recorded_as_refused_not_as_waiting(tmp_path) -> None:
    space = make_space(tmp_path)
    with service.registry_for(space) as registry:
        flow = registry.open_flow("cloudflare.com")
        registry.record_outcome(flow.id, "refused", reason="the sender failed authentication", decision="refuse")
        stored = registry.flow(flow.id)
    assert stored is not None
    assert stored.status == "refused"
    assert stored.decision == "refuse"
    assert "authentication" in stored.outcome


def test_the_ignore_press_closes_the_flow(tmp_path) -> None:
    space = make_space(tmp_path)
    with service.registry_for(space) as registry:
        flow = registry.open_flow("cloudflare.com")
        registry.record_outcome(flow.id, "held", reason="held", decision="present")
    answer = asyncio.run(cards.act("otp.drop", {"flow": flow.id, "space": str(tmp_path)}))
    assert "Ignored" in answer
    with service.registry_for(space) as registry:
        stored = registry.flow(flow.id)
    assert stored is not None and stored.status == "dropped"


# ------------------------------------------------------------------------- the service


def test_a_held_code_is_stored_so_it_can_still_be_used(tmp_path) -> None:
    space = make_space(tmp_path)
    with service.registry_for(space) as registry:
        flow = registry.open_flow("cloudflare.com")  # the mail comes from o2switch.fr
    outcome = service.analyse(otp_mail(alias=flow.alias), paths=space)
    assert outcome.decision == "present"
    assert outcome.masked.endswith("3920")
    with service.registry_for(space) as registry:
        code = registry.peek_code(flow.id)
        stored = registry.flow(flow.id)
    assert code is not None and code.value == "483920"
    assert stored is not None and stored.status == "held"


def test_a_refused_code_is_not_kept(tmp_path) -> None:
    space = make_space(tmp_path)
    with service.registry_for(space) as registry:
        flow = registry.open_flow("o2switch.fr")
    # A lookalike of the flow's own domain: the gate must not take a code from it.
    outcome = service.analyse(otp_mail(alias=flow.alias, sender="no-reply@o2swltch.fr"), paths=space)
    assert outcome.decision == "refuse"
    with service.registry_for(space) as registry:
        assert registry.peek_code(flow.id) is None
        stored = registry.flow(flow.id)
    assert stored is not None and stored.status == "refused"
