"""Template learning writes: an install gets better at its own senders, after success only.

Learning is deliberately downstream of a confirmed fill. A false positive at extraction
time must not teach the registry to expect it, so these tests pin both halves: the
staged template exists after an automatic-fill decision, and nothing is learned when the
message was only presented.
"""

from __future__ import annotations

from datetime import datetime, timezone

import yaml

from navig_email.otp import service
from navig_email.otp.fingerprints import TemplateStore
from navig_email.space import MailroomPaths


def make_space(tmp_path) -> MailroomPaths:
    (tmp_path / ".navig").mkdir()
    (tmp_path / "mailroom").mkdir()
    (tmp_path / ".navig" / "config.yaml").write_text(
        yaml.safe_dump({"mailroom": {"otp": {"enabled": True, "alias_domain": "cybesis.com"}}}),
        encoding="utf-8",
    )
    return MailroomPaths(tmp_path)


def mail(*, alias: str, sender: str = "no-reply@higgsfield.ai") -> dict:
    return {
        "id": "m1",
        "from": f"Service <{sender}>",
        "to": f"Client <{alias}>",
        "subject": "112312 is your verification code",
        "body": "112312 is your OTP code for Higgsfield AI.",
        "snippet": "112312 is your OTP",
        "headers": {"authentication-results": f"mx.google.com; spf=pass smtp.mailfrom={sender}; dmarc=pass"},
        "date": datetime.now(timezone.utc).isoformat(),
        "labels": ["INBOX"],
    }


def _confirm_fill(paths, flow_id: str) -> None:
    """What the browser bridge does after a verified fill."""
    with service.registry_for(paths) as registry:
        registry.record_outcome(flow_id, "filled", reason="code entered and the page moved on")


def test_a_staged_template_is_learned_after_a_confirmed_fill(tmp_path) -> None:
    paths = make_space(tmp_path)
    with service.registry_for(paths) as registry:
        flow = registry.open_flow("higgsfield.ai")
    outcome = service.analyse(mail(alias=flow.alias), paths=paths)
    assert outcome.decision == "autofill"
    _confirm_fill(paths, flow.id)
    learned = service.learn_from_flow(paths, flow.id)
    assert learned is not None
    assert learned["sender_domain"] == "higgsfield.ai"
    assert learned["shape"] == "digits"
    assert paths.otp_templates.exists()
    templates = TemplateStore.load(
        __import__("json").loads(paths.otp_templates.read_text(encoding="utf-8"))
    )
    assert "higgsfield.ai" in templates.templates
    assert templates.templates["higgsfield.ai"].source == "learned"


def test_an_unconfirmed_fill_teaches_nothing(tmp_path) -> None:
    paths = make_space(tmp_path)
    with service.registry_for(paths) as registry:
        flow = registry.open_flow("higgsfield.ai")
    assert service.analyse(mail(alias=flow.alias), paths=paths).decision == "autofill"
    assert service.learn_from_flow(paths, flow.id) is None  # status is "ready", not "filled"
    assert service.learn_from_flow(paths, flow.id, require_filled=False) is not None


def test_presented_mail_teaches_nothing(tmp_path) -> None:
    paths = make_space(tmp_path)
    with service.registry_for(paths) as registry:
        flow = registry.open_flow("higgsfield.ai")
    # A sender this flow does not expect, and no alias: the gates hold the code.
    outcome = service.analyse(
        mail(alias="someone@elsewhere.tld", sender="no-reply@mailer.example"), paths=paths
    )
    assert outcome.decision == "present"
    _confirm_fill(paths, flow.id)
    assert service.learn_from_flow(paths, flow.id) is None


def test_listing_splits_seeds_from_learned(tmp_path) -> None:
    paths = make_space(tmp_path)
    with service.registry_for(paths) as registry:
        flow = registry.open_flow("higgsfield.ai")
    service.analyse(mail(alias=flow.alias), paths=paths)
    _confirm_fill(paths, flow.id)
    service.learn_from_flow(paths, flow.id)
    all_rows = service.list_templates(paths)
    learned = service.list_templates(paths, learned_only=True)
    assert any(row["source"] == "seed" for row in all_rows)
    assert [row["sender_domain"] for row in learned] == ["higgsfield.ai"]


def test_repeated_confirmation_raises_support(tmp_path) -> None:
    paths = make_space(tmp_path)
    learned = None
    for _ in range(2):
        with service.registry_for(paths) as registry:
            flow = registry.open_flow("higgsfield.ai")
        service.analyse(mail(alias=flow.alias), paths=paths)
        _confirm_fill(paths, flow.id)
        learned = service.learn_from_flow(paths, flow.id)
    assert learned is not None and learned["support"] >= 2
