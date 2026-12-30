"""Collectors: domain normalisation, the DNSFilter tri-state, report rendering."""

from __future__ import annotations

import pytest

from navig_domain_audit import collect
from navig_domain_audit.report import render


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("example.com", "example.com"),
        ("https://Example.COM/path?x=1", "example.com"),
        ("  target.example.net.  ", "target.example.net"),
        ("user@example.com", "example.com"),
        ("example.com:443", "example.com"),
    ],
)
def test_normalise_domain(raw, expected):
    assert collect.normalise_domain(raw) == expected


@pytest.mark.parametrize("bad", ["", "localhost", "https://", "no-dot"])
def test_normalise_domain_rejects(bad):
    with pytest.raises(ValueError):
        collect.normalise_domain(bad)


def test_dnsfilter_reports_indeterminate_when_resolver_sinkholes(monkeypatch):
    """Target, benign and known-bad all answering the same IP = no information."""

    def fake_udp(server, name, rtype="A", *, timeout=4.0, port=53):
        return {"status": "NOERROR", "rcode": 0, "answers": ["45.253.131.226"]}

    monkeypatch.setattr(collect, "udp_dns", fake_udp)
    monkeypatch.setattr(collect, "http_request", lambda *a, **k: {"headers": {}, "status": 200, "body": b""})
    result = collect._dnsfilter("target.example.net", 4.0)
    assert result["verdict"] == "indeterminate"
    assert "not mapped to a deployment" in result["reason"]
    assert result["sinkhole"] == "45.253.131.226"


def test_dnsfilter_reports_blocked_when_target_matches_bad_control(monkeypatch):
    def fake_udp(server, name, rtype="A", *, timeout=4.0, port=53):
        if name == collect.DNSFILTER_CONTROL_BAD:
            return {"status": "NOERROR", "rcode": 0, "answers": ["203.0.113.9"]}
        if name == collect.DNSFILTER_CONTROL:
            return {"status": "NOERROR", "rcode": 0, "answers": ["203.0.113.1"]}
        return {"status": "NOERROR", "rcode": 0, "answers": ["203.0.113.9"]}

    monkeypatch.setattr(collect, "udp_dns", fake_udp)
    result = collect._dnsfilter("bad.example", 4.0)
    assert result["verdict"] == "blocked"


def test_dnsfilter_reports_clean_when_target_differs_from_bad_control(monkeypatch):
    def fake_udp(server, name, rtype="A", *, timeout=4.0, port=53):
        if name == collect.DNSFILTER_CONTROL_BAD:
            return {"status": "NOERROR", "rcode": 0, "answers": ["203.0.113.9"]}
        if name == collect.DNSFILTER_CONTROL:
            return {"status": "NOERROR", "rcode": 0, "answers": ["203.0.113.1"]}
        return {"status": "NOERROR", "rcode": 0, "answers": ["203.0.113.1"]}

    monkeypatch.setattr(collect, "udp_dns", fake_udp)
    result = collect._dnsfilter("good.example", 4.0)
    assert result["verdict"] == "clean"


def test_whois_text_parsing():
    text = "\n".join(
        [
            "Domain Name: example.cx",
            "Creation Date: 2023-09-23T18:27:44Z",
            "Registry Expiry Date: 2027-09-23T18:27:44Z",
            "Registrar: CentralNic Ltd",
            "Domain Status: clientTransferProhibited https://icann.org/epp",
            "Name Server: cheryl.ns.cloudflare.com",
            "DNSSEC: unsigned",
        ]
    )
    parsed = collect._parse_whois_text(text)
    assert parsed["created"].startswith("2023-09-23")
    assert parsed["dnssec_signed"] is False
    assert parsed["registrant"] is None
    assert parsed["status"] == ["clientTransferProhibited"]
    assert parsed["nameservers"] == ["cheryl.ns.cloudflare.com"]


def test_report_renders_every_section():
    report = {
        "domain": "example.com",
        "meta": {"started_at": "2026-10-23T12:00:00Z", "tool": "navig-domain-audit", "version": "0.1.0"},
        "rdap": {"ok": True, "created": "2019-01-01", "registrant": None, "registrar": {"name": "R"}},
        "dns": {"ok": True, "dnssec_signed": False, "caa": [], "a": ["1.2.3.4"], "wildcard": False},
        "tls": {
            "ok": True,
            "protocol": "TLSv1.3",
            "cipher": {"name": "TLS_AES_256_GCM_SHA384", "bits": 256},
            "protocols": {"TLSv1": False, "TLSv1.1": False},
            "leaf": {"subject": "CN=example.com", "san": ["example.com"]},
            "chain_valid": True,
            "chain": [],
        },
        "ct": {"ok": True, "count": 3, "issuers": {}, "names": ["example.com"]},
        "email": {"ok": True, "dmarc": {"p": "reject", "raw": "v=DMARC1; p=reject"}},
        "reputation": {"gsb": {"ok": True, "listed": False}, "dnsfilter": {"verdict": "indeterminate", "reason": "x"}},
        "headers": {"ok": True, "security_headers": {}},
        "content": {"signals": [], "payment_rails": []},
        "score": {"total": 42, "max": 100, "band": "moderate", "criteria": []},
        "findings": [
            {"id": "DNS-01", "severity": "P1", "title": "DNSSEC unsigned", "evidence": "n/a", "fix": "sign"}
        ],
    }
    markdown = render(report)
    for heading in ("Verdict", "Identity / WHOIS", "DNS posture", "TLS metadata", "Email authentication", "Reputation", "Scam-risk score", "Findings & fixes"):
        assert heading in markdown
    assert "42 / 100" in markdown
    assert "DNS-01" in markdown
