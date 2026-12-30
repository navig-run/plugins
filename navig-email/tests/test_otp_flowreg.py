"""The flow registry: aliases, correlation, expiry, and hot codes.

The registry is the safety-critical part of the pipeline: it is what turns "a code
arrived" into "a code arrived *for this attempt*". These tests pin the contract — the
alias format signup forms accept, the confidence tiers, and the rule that a code is
read once and then gone.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from navig_email.flowreg import FlowRegistry, hash_code, new_alias


def registry(tmp_path, **kwargs) -> FlowRegistry:
    return FlowRegistry(tmp_path / "flows.db", alias_domain="cybesis.com", **kwargs)


def test_alias_is_hyphenated_on_the_operators_domain() -> None:
    alias = new_alias("cybesis.com")
    assert alias.startswith("nav-")
    local, domain = alias.split("@")
    assert domain == "cybesis.com"
    assert len(local) == len("nav-") + 8
    assert "+" not in alias  # plus-addressing is rejected by too many signup forms


def test_open_flow_mints_a_unique_alias(tmp_path) -> None:
    with registry(tmp_path) as reg:
        first = reg.open_flow("o2switch.fr")
        second = reg.open_flow("o2switch.fr")
    assert first.alias != second.alias
    assert first.target_domain == "o2switch.fr"
    assert first.expected_senders[0] == "o2switch.fr"
    assert first.expires_at > first.started_at


def test_alias_match_correlates_at_full_confidence(tmp_path) -> None:
    with registry(tmp_path) as reg:
        flow = reg.open_flow("o2switch.fr")
        found, confidence = reg.correlate(
            {"to": f"Client <{flow.alias}>", "from": "no-reply@o2switch.fr"}
        )
    assert found is not None and found.id == flow.id
    assert confidence == 1.0


def test_sender_domain_fallback_is_weaker(tmp_path) -> None:
    with registry(tmp_path) as reg:
        flow = reg.open_flow("o2switch.fr")
        found, confidence = reg.correlate({"to": "someone@elsewhere.tld", "from": "no-reply@o2switch.fr"})
    assert found is not None and found.id == flow.id
    assert confidence == 0.75


def test_a_lookalike_sender_never_correlates(tmp_path) -> None:
    with registry(tmp_path) as reg:
        reg.open_flow("o2switch.fr")
        found, confidence = reg.correlate({"to": "me@elsewhere.tld", "from": "no-reply@o2sw1tch.fr"})
    assert found is None
    assert confidence == 0.0


def test_an_expired_flow_does_not_correlate(tmp_path) -> None:
    with registry(tmp_path) as reg:
        flow = reg.open_flow("o2switch.fr", ttl_min=1, now=time.time() - 3600)
        found, _ = reg.correlate({"to": flow.alias, "from": "no-reply@o2switch.fr"})
        swept = reg.sweep()
    assert found is None
    assert swept == 1


def test_code_is_read_once_and_then_purged(tmp_path) -> None:
    from navig_email.otp.extractor import Candidate, Extraction

    with registry(tmp_path) as reg:
        flow = reg.open_flow("o2switch.fr")
        extraction = Extraction(
            decision="autofill",
            kind="code",
            candidates=[Candidate("483920", "digits", 1.0)],
            reason="test",
        )
        reg.store_code(flow.id, extraction)
        assert reg.peek_masked(flow.id).endswith("3920")
        first = reg.take_code(flow.id)
        second = reg.take_code(flow.id)
    assert first is not None and first.value == "483920"
    assert second is None


def test_marked_codes_are_remembered_for_reuse_rejection(tmp_path) -> None:
    from navig_email.otp.extractor import Candidate, Extraction

    with registry(tmp_path) as reg:
        flow = reg.open_flow("o2switch.fr")
        reg.store_code(
            flow.id,
            Extraction(decision="autofill", kind="code", candidates=[Candidate("112233", "digits", 1.0)]),
        )
        reg.mark_used(flow.id, sender_domain="o2switch.fr")
        used = reg.used_hashes()
    assert hash_code("112233") in used


def test_expiry_of_a_code_drops_it(tmp_path) -> None:
    from navig_email.otp.extractor import Candidate, Extraction

    with registry(tmp_path) as reg:
        flow = reg.open_flow("o2switch.fr")
        reg.store_code(
            flow.id,
            Extraction(decision="autofill", kind="code", candidates=[Candidate("223344", "digits", 1.0)]),
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        )
        reg.sweep()
        assert reg.peek_code(flow.id) is None


def test_audit_records_decisions_without_codes(tmp_path) -> None:
    with registry(tmp_path) as reg:
        flow = reg.open_flow("o2switch.fr")
        reg.record_outcome(flow.id, "held", reason="plausible", masked="••3920",
                           sender_domain="o2switch.fr", decision="present")
        rows = reg.audit()
    assert rows and rows[0]["decision"] == "present"
    assert rows[0]["masked"] == "••3920"
    assert "483920" not in str(rows)
