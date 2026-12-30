"""Regressions from the historical PR review of the one-time-code pipeline."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from test_otp_service import make_space, otp_mail

from navig_email.otp import cards, extractor, service


def _flow(paths, **kw):
    with service.registry_for(paths) as registry:
        return registry.open_flow("o2switch.fr", **kw)


def _peek(paths, flow_id):
    with service.registry_for(paths) as registry:
        return registry.peek_code(flow_id), registry.flow(flow_id)


def test_unverified_sender_is_presented_never_entered(tmp_path) -> None:
    paths = make_space(tmp_path)
    flow = _flow(paths)
    mail = otp_mail(alias=flow.alias)
    mail["headers"] = {}
    outcome = service.analyse(mail, paths=paths)
    assert outcome.decision == "present" and outcome.submit is False


def test_sender_only_correlation_persists_no_submit_permission(tmp_path) -> None:
    paths = make_space(tmp_path)
    flow = _flow(paths)
    outcome = service.analyse(otp_mail(alias="someone@elsewhere.tld"), paths=paths)
    assert outcome.decision == "autofill" and outcome.submit is False
    code, stored = _peek(paths, flow.id)
    assert code is not None and stored.submit is False


def test_a_newer_code_still_lands_on_a_held_or_ready_flow(tmp_path) -> None:
    paths = make_space(tmp_path)
    flow = _flow(paths)
    service.analyse(otp_mail(alias=flow.alias), paths=paths)
    again = otp_mail(alias=flow.alias)
    again["body"] = again["body"].replace("483920", "771204")
    assert service.analyse(again, paths=paths).flow_id == flow.id
    assert _peek(paths, flow.id)[0].value == "771204"


def test_an_expired_code_is_not_handed_out(tmp_path) -> None:
    paths = make_space(tmp_path)
    flow = _flow(paths)
    extraction = extractor.extract(otp_mail(alias=flow.alias))
    with service.registry_for(paths) as registry:
        registry.store_code(flow.id, extraction,
                            expires_at=datetime.now(timezone.utc) - timedelta(seconds=5))
        assert registry.take_code(flow.id) is None
        assert registry.peek_code(flow.id) is None


def test_a_consumed_code_is_remembered_for_the_reuse_gate(tmp_path) -> None:
    paths = make_space(tmp_path)
    flow = _flow(paths)
    service.analyse(otp_mail(alias=flow.alias), paths=paths)
    with service.registry_for(paths) as registry:
        registry.take_code(flow.id)
        registry.mark_used(flow.id)
        assert len(registry.used_hashes()) == 1


def test_an_ignored_card_cannot_be_used(tmp_path, monkeypatch) -> None:
    paths = make_space(tmp_path)
    flow = _flow(paths)
    service.analyse(otp_mail(alias=flow.alias), paths=paths)
    from navig_email.otp import fill

    monkeypatch.setattr("navig_email.space.paths_for", lambda _name: paths)
    monkeypatch.setattr(fill, "available", lambda: True)
    filled: list[str] = []
    monkeypatch.setattr(fill, "fill_for_paths",
                        lambda *a, **k: filled.append("x") or {"success": True})
    args = {"space": "s", "flow": flow.id}
    asyncio.run(cards.act("otp.drop", args))
    reply = asyncio.run(cards.act("otp.use", args))
    assert filled == [] and "dropped" in reply
    assert _peek(paths, flow.id)[0] is None


def test_an_undelivered_card_is_retried(tmp_path) -> None:
    paths = make_space(tmp_path)
    flow = _flow(paths)
    outcome = service.analyse(otp_mail(alias=flow.alias), paths=paths)
    assert cards.deliver([outcome], paths=paths, notify=lambda *a, **k: False) == 0
    pending = (paths.state_dir / "pending_otp_cards.json").read_text(encoding="utf-8")
    assert "483920" not in pending
    sent: list[str] = []
    assert cards.deliver([], paths=paths,
                         notify=lambda text, keyboard=None: sent.append(text) or True) == 1
    assert flow.id in sent[0]
    assert cards.deliver([], paths=paths, notify=lambda *a, **k: True) == 0


def test_a_dry_run_holds_no_code_and_touches_no_flow(tmp_path) -> None:
    paths = make_space(tmp_path)
    flow = _flow(paths)
    outcomes = service.scan([otp_mail(alias=flow.alias)], paths=paths, dry_run=True)
    assert outcomes[0].decision == "autofill" and outcomes[0].masked
    code, stored = _peek(paths, flow.id)
    assert code is None and stored.status == "active"


def test_a_dry_run_sends_no_sms(tmp_path, monkeypatch) -> None:
    from fake_gmail import FakeGmail, raw_message

    from navig_email import sms, watch as W

    fake = FakeGmail()

    async def connector(account=None):
        return fake

    texts: list[str] = []
    monkeypatch.setattr(W.account, "connector", connector)
    monkeypatch.setattr(sms, "configured", lambda: True)
    monkeypatch.setattr(sms, "send_code", lambda code, **k: texts.append(code) or (True, ""))
    paths = make_space(tmp_path)
    asyncio.run(W.run(paths, []))  # seeds
    flow = _flow(paths)
    mail = otp_mail(alias=flow.alias)
    message = raw_message("m1", thread="t1", frm=mail["from"], to=mail["to"],
                          subject=mail["subject"], date=datetime.now(timezone.utc).isoformat()[:19],
                          labels=["INBOX"], body=mail["body"])
    message["payload"]["headers"].append(
        {"name": "Authentication-Results", "value": mail["headers"]["authentication-results"]})
    fake.add(message)
    assert asyncio.run(W.run(paths, [], dry_run=True)).otp == {"autofill": 1}
    assert texts == []
