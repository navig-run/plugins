"""The service seam: one message in, one safe decision out.

This is the path the watch pass runs. It pins the part that matters operationally —
an alias-addressed, authenticated OTP mail is resolved and held for the fill step; its
code never reaches the audit trail; a disabled pipeline does nothing at all.
"""

from __future__ import annotations

from datetime import datetime, timezone

import yaml

from navig_email.otp import service
from navig_email.space import MailroomPaths


def make_space(tmp_path, *, enabled: bool = True, alias_domain: str = "cybesis.com") -> MailroomPaths:
    (tmp_path / ".navig").mkdir()
    (tmp_path / "mailroom").mkdir()
    (tmp_path / ".navig" / "config.yaml").write_text(
        yaml.safe_dump({"mailroom": {"otp": {"enabled": enabled, "alias_domain": alias_domain}}}),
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


def test_disabled_pipeline_resolves_nothing(tmp_path) -> None:
    paths = make_space(tmp_path, enabled=False)
    assert service.enabled(paths) is False
    assert service.scan([otp_mail(alias="nav-abc12345@cybesis.com")], paths=paths) == []


def test_alias_match_resolves_and_holds_the_code(tmp_path) -> None:
    paths = make_space(tmp_path)
    with service.registry_for(paths) as registry:
        flow = registry.open_flow("o2switch.fr")
    outcome = service.analyse(otp_mail(alias=flow.alias), paths=paths)
    assert outcome.decision == "autofill"
    assert outcome.correlation == 1.0
    assert outcome.submit is True
    assert outcome.masked.endswith("3920")
    with service.registry_for(paths) as registry:
        code = registry.peek_code(flow.id)
        audit = registry.audit()
    assert code is not None and code.value == "483920"
    assert audit and audit[0]["decision"] == "autofill"


def test_the_code_never_reaches_the_audit_trail(tmp_path) -> None:
    paths = make_space(tmp_path)
    with service.registry_for(paths) as registry:
        flow = registry.open_flow("o2switch.fr")
    service.analyse(otp_mail(alias=flow.alias), paths=paths)
    with service.registry_for(paths) as registry:
        audit_text = str(registry.audit())
    assert "483920" not in audit_text
    assert "3920" in audit_text  # masked tail is allowed


def test_unmatched_message_without_a_flow_is_only_presented(tmp_path) -> None:
    paths = make_space(tmp_path)
    outcome = service.analyse(otp_mail(alias="nav-ffffffff@cybesis.com"), paths=paths)
    assert outcome.decision == "present"
    assert outcome.correlation == 0.0


def test_public_outcome_hides_the_value(tmp_path) -> None:
    paths = make_space(tmp_path)
    with service.registry_for(paths) as registry:
        flow = registry.open_flow("o2switch.fr")
    outcome = service.analyse(otp_mail(alias=flow.alias), paths=paths)
    assert "483920" not in str(outcome.to_public())
    assert outcome.to_public()["masked"].endswith("3920")
