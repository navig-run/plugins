"""Orchestrator — one call, one report.

The order matters only for evidence reuse: headers feed content, CT names feed
the subdomain sweep. Every step is isolated, so a dead collector costs its own
section and nothing else.

``run_audit`` is synchronous and network-bound on purpose: it is called from the
CLI, and the agent tool wraps it with ``asyncio.to_thread``. One code path, two doors.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from . import __version__, collect, report as report_mod, score as score_mod, store

__all__ = ["run_audit", "derive_findings", "TOOL"]

TOOL = "navig-domain-audit"


def _iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def derive_findings(report: dict) -> list[dict]:
    """Deterministic findings from collected evidence. No opinions without a check."""
    findings: list[dict] = []
    dns = report.get("dns") or {}
    tls = report.get("tls") or {}
    email = report.get("email") or {}
    headers = report.get("headers") or {}
    sec = headers.get("security_headers") or {}
    rep = report.get("reputation") or {}
    leaf = tls.get("leaf") or {}
    domain = report.get("domain", "")

    if dns.get("ok") and not dns.get("dnssec_signed"):
        findings.append(
            {
                "id": "DNS-01",
                "severity": "P1",
                "title": "DNSSEC is not signed",
                "evidence": "no DS/DNSKEY answer; registry reports the delegation unsigned",
                "fix": "enable DNSSEC at the DNS provider and publish the DS at the registrar; "
                       f"verify with `dig +dnssec {domain} DS @1.1.1.1`",
            }
        )
    if dns.get("ok") and not dns.get("caa"):
        findings.append(
            {
                "id": "DNS-02",
                "severity": "P1",
                "title": "No CAA record — any CA may issue",
                "evidence": "CAA query returned NODATA",
                "fix": f'publish `0 issue` records for the CAs actually in use, plus '
                       f'`0 iodef "mailto:security@{domain}"`',
            }
        )
    csp = sec.get("content-security-policy")
    csp_ro = sec.get("content-security-policy-report-only")
    if csp_ro and (not csp or len(csp) < 120):
        findings.append(
            {
                "id": "WEB-01",
                "severity": "P1",
                "title": "Content-Security-Policy is report-only",
                "evidence": f"enforcing header = {csp or 'absent'!r}; full policy sits in report-only",
                "fix": "promote the report-only policy to `Content-Security-Policy` once the "
                       "report endpoint is quiet, keeping report-only on a canary path",
            }
        )
    hsts = sec.get("strict-transport-security")
    if hsts:
        lowered = hsts.lower()
        max_age = 0
        for part in lowered.split(";"):
            if part.strip().startswith("max-age="):
                try:
                    max_age = int(part.strip().split("=", 1)[1])
                except ValueError:
                    max_age = 0
        problems = []
        if max_age < 31536000:
            problems.append(f"max-age={max_age} (< 1 year)")
        if "includesubdomains" not in lowered:
            problems.append("no includeSubDomains")
        if "preload" not in lowered:
            problems.append("no preload")
        if problems:
            findings.append(
                {
                    "id": "WEB-02",
                    "severity": "P2",
                    "title": "HSTS is present but incomplete",
                    "evidence": hsts,
                    "fix": "`max-age=63072000; includeSubDomains; preload` — only after every "
                           "subdomain is HTTPS-only (preload is hard to reverse)",
                }
            )
    elif headers.get("ok"):
        findings.append(
            {
                "id": "WEB-02",
                "severity": "P2",
                "title": "No HSTS",
                "evidence": "no strict-transport-security header on the apex",
                "fix": "add HSTS after confirming HTTPS-only across subdomains",
            }
        )

    dmarc = email.get("dmarc") or {}
    if email.get("ok"):
        if not dmarc:
            findings.append(
                {
                    "id": "MAIL-01",
                    "severity": "P1",
                    "title": "No DMARC record",
                    "evidence": f"_dmarc.{domain} returned nothing",
                    "fix": f'publish `v=DMARC1; p=reject; rua=mailto:dmarc@{domain}`',
                }
            )
        else:
            if not dmarc.get("rua"):
                findings.append(
                    {
                        "id": "MAIL-02",
                        "severity": "P2",
                        "title": "DMARC has no reporting address",
                        "evidence": dmarc.get("raw"),
                        "fix": "add `rua`/`ruf` and `fo=1` — a reject policy without reports "
                               "blocks spoofing but hides it",
                    }
                )
            if not email.get("mta_sts"):
                findings.append(
                    {
                        "id": "MAIL-03",
                        "severity": "P2",
                        "title": "No MTA-STS / TLS-RPT",
                        "evidence": f"_mta-sts.{domain} and _smtp._tls.{domain} are absent",
                        "fix": "publish the MTA-STS TXT + policy file (`mode: enforce`) and a "
                               "`_smtp._tls` aggregate-report address",
                    }
                )

    san = leaf.get("san") or []
    wildcard = [name for name in san if str(name).startswith("*.")]
    if wildcard:
        findings.append(
            {
                "id": "TLS-01",
                "severity": "P2",
                "title": "Wildcard certificate in the current leaf",
                "evidence": ", ".join(wildcard),
                "fix": "prefer per-host certificates; a wildcard plus no CAA means one issuance "
                       "covers the whole namespace",
            }
        )

    protocols = tls.get("protocols") or {}
    legacy = [name for name in ("TLSv1", "TLSv1.1") if protocols.get(name)]
    if legacy:
        findings.append(
            {
                "id": "TLS-02",
                "severity": "P1",
                "title": f"Legacy TLS accepted: {', '.join(legacy)}",
                "evidence": "handshake succeeded with a deprecated protocol version",
                "fix": "disable TLS 1.0/1.1 at the edge",
            }
        )

    dnsfilter = rep.get("dnsfilter") or {}
    if dnsfilter.get("verdict") == "indeterminate":
        findings.append(
            {
                "id": "REP-01",
                "severity": "P3",
                "title": "DNSFilter category unreadable from this vantage",
                "evidence": dnsfilter.get("reason", ""),
                "fix": "query the DNSFilter domains API with a token, or read the dashboard; "
                       "do not report a block verdict from a bare resolver query",
            }
        )
    gsb = rep.get("gsb") or {}
    if gsb.get("listed"):
        findings.append(
            {
                "id": "REP-02",
                "severity": "P1",
                "title": "Listed by Google Safe Browsing",
                "evidence": str(gsb.get("flags")),
                "fix": "request a review after removing the offending content and rotating any "
                       "compromised credentials",
            }
        )
    return findings


def run_audit(
    domain: str,
    *,
    sweep: bool = True,
    timeout: float = 12.0,
    save: bool = True,
    content_signals: bool = True,
) -> dict:
    """Collect, score, render and (optionally) persist one audit."""
    domain = collect.normalise_domain(domain)
    started = _iso_now()
    t_start = time.time()
    blocks: dict[str, dict] = {}
    timings: dict[str, float] = {}

    def step(name: str, fn) -> dict:
        begin = time.time()
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001 — one dead collector, not a dead audit
            value = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        timings[name] = round(time.time() - begin, 2)
        blocks[name] = value
        return value

    step("rdap", lambda: collect.collect_rdap(domain, timeout=timeout))
    step("dns", lambda: collect.collect_dns(domain, timeout=timeout))
    step("tls", lambda: collect.collect_tls(domain, timeout=timeout))
    step("ct", lambda: collect.collect_ct(domain, timeout=max(timeout, 45.0)))
    step("email", lambda: collect.collect_email(domain, timeout=timeout))
    step("headers", lambda: collect.collect_headers(domain, timeout=timeout))
    if content_signals:
        step("content", lambda: collect.collect_content(blocks.get("headers") or {}))
    step("reputation", lambda: collect.collect_reputation(domain, timeout=timeout))

    ct = blocks.get("ct") or {}
    if sweep and ct.get("ok") and ct.get("names"):
        step(
            "subdomains",
            lambda: collect.sweep_subdomains(ct["names"], timeout=timeout),
        )

    report = {
        "meta": {
            "tool": TOOL,
            "version": __version__,
            "started_at": started,
            "finished_at": _iso_now(),
            "duration_s": round(time.time() - t_start, 2),
            "timings": timings,
            "scope": "passive only",
        },
        "domain": domain,
    }
    for key in ("rdap", "dns", "tls", "ct", "email", "headers", "content", "reputation", "subdomains"):
        if key in blocks:
            report[key] = blocks[key]
    report["score"] = score_mod.evaluate(report)
    report["findings"] = derive_findings(report)
    if save:
        report["paths"] = store.save(report, report_mod.render(report))
    return report
