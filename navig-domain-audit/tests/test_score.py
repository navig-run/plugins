"""Scoring must be deterministic, bounded and traceable."""

from __future__ import annotations

from navig_domain_audit.score import RUBRIC, band_for, evaluate, explain


def _base_report() -> dict:
    return {
        "domain": "example.com",
        "rdap": {
            "ok": True,
            "created": "2019-01-01T00:00:00Z",
            "status": ["clientTransferProhibited"],
            "registrant": {"name": "Example Inc", "email": "noc@example.com"},
        },
        "dns": {
            "ok": True,
            "dnssec_signed": True,
            "caa": ['0 issue "pki.goog"'],
            "wildcard": False,
            "infrastructure": {"provider": "Cloudflare"},
        },
        "tls": {
            "ok": True,
            "protocol": "TLSv1.3",
            "protocols": {"TLSv1": False, "TLSv1.1": False, "TLSv1.2": True, "TLSv1.3": True},
            "chain_valid": True,
            "leaf": {"san": ["example.com"]},
        },
        "email": {
            "ok": True,
            "mx": ["10 mx.example.com."],
            "spf": "v=spf1 -all",
            "dmarc": {"raw": "v=DMARC1; p=reject; rua=mailto:d@example.com", "p": "reject", "rua": "mailto:d@example.com"},
            "dkim_selectors": {"default": "v=DKIM1;p=..."},
            "mta_sts": "v=STSv1; id=1",
        },
        "reputation": {
            "gsb": {"ok": True, "listed": False},
            "sucuri": {"ok": True, "blacklisted": False},
        },
        "headers": {"security_headers": {"strict-transport-security": "max-age=63072000"}},
        "content": {"signals": [], "payment_rails": ["Stripe"]},
    }


def test_weights_sum_to_100():
    assert sum(item["weight"] for item in RUBRIC) == 100


def test_clean_report_scores_low():
    result = evaluate(_base_report())
    assert result["total"] <= 20
    assert result["band"] in ("very low", "low")


def test_broken_report_scores_higher_than_clean():
    clean = evaluate(_base_report())
    broken = _base_report()
    broken["rdap"]["registrant"] = None
    broken["rdap"]["created"] = "2026-10-01T00:00:00Z"
    broken["dns"] = {"ok": True, "dnssec_signed": False, "caa": [], "wildcard": True}
    broken["tls"]["protocols"]["TLSv1"] = True
    broken["email"]["dmarc"] = None
    broken["email"]["mta_sts"] = None
    broken["reputation"]["gsb"]["listed"] = True
    result = evaluate(broken)
    assert result["total"] > clean["total"]
    assert result["total"] >= 60


def test_deterministic():
    first = evaluate(_base_report())
    second = evaluate(_base_report())
    assert first == second


def test_total_is_bounded_and_matches_sum():
    result = evaluate(_base_report())
    assert 0 <= result["total"] <= 100
    assert result["total"] == sum(item["score"] for item in result["criteria"])


def test_bands_cover_the_range():
    assert band_for(0) == "very low"
    assert band_for(39) == "low"
    assert band_for(60) == "moderate"
    assert band_for(79) == "elevated"
    assert band_for(100) == "high"


def test_every_criterion_has_a_reason():
    result = evaluate(_base_report())
    for item in result["criteria"]:
        assert item["reasons"], f"{item['id']} produced no traceable reason"


def test_explain_returns_a_copy():
    rubric = explain()
    rubric[0]["weight"] = 999
    assert RUBRIC[0]["weight"] == 20
