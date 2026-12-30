"""Markdown renderer — the report an analyst can hand over.

Everything printed here comes from the report dict; no network, no re-derivation.
That is the point: the Markdown and the JSON cannot disagree.
"""

from __future__ import annotations

__all__ = ["render"]

BAND_EMOJI = {
    "very low": "🟢",
    "low": "🟢",
    "moderate": "🟡",
    "elevated": "🟠",
    "high": "🔴",
}


def _cell(value) -> str:
    text = "—" if value in (None, "", [], {}) else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _table(headers: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        out.append("| " + " | ".join(_cell(item) for item in row) + " |")
    return "\n".join(out)


def render(report: dict) -> str:
    domain = report.get("domain", "?")
    meta = report.get("meta") or {}
    rdap = report.get("rdap") or {}
    dns = report.get("dns") or {}
    tls = report.get("tls") or {}
    ct = report.get("ct") or {}
    email = report.get("email") or {}
    rep = report.get("reputation") or {}
    content = report.get("content") or {}
    scored = report.get("score") or {}
    findings = report.get("findings") or []
    paths = report.get("paths") or {}

    band = scored.get("band", "?")
    total = scored.get("total", "?")
    lines: list[str] = []

    lines.append(f"# {domain} — passive external security audit")
    lines.append("")
    lines.append(f"- **Run:** {meta.get('started_at', '?')} → {meta.get('finished_at', '?')}")
    lines.append(f"- **Tool:** `{meta.get('tool', 'navig-domain-audit')}` {meta.get('version', '')}")
    lines.append("- **Scope:** passive only — RDAP/WHOIS, DNS, TLS, Certificate Transparency, "
                 "public reputation engines. No authentication, no payloads, no scanning.")
    lines.append("")
    lines.append("## Verdict")
    lines.append("")
    lines.append(
        _table(
            ["Dimension", "Result"],
            [
                ["Scam-risk score", f"**{total} / 100 — {band.upper()}** {BAND_EMOJI.get(band, '')}"],
                ["WHOIS concealment", _whois_verdict(rdap)],
                ["DNSSEC", "signed" if dns.get("dnssec_signed") else "**unsigned**"],
                ["CAA", "present" if dns.get("caa") else "**absent**"],
                ["TLS", _tls_verdict(tls)],
                ["Email auth", _email_verdict(email)],
                ["DNSFilter", (rep.get("dnsfilter") or {}).get("verdict", "unknown")],
                ["Open findings", f"{sum(1 for f in findings if f['severity'] == 'P1')} P1 · "
                                  f"{sum(1 for f in findings if f['severity'] == 'P2')} P2 · "
                                  f"{sum(1 for f in findings if f['severity'] == 'P3')} P3"],
            ],
        )
    )
    lines.append("")

    # identity
    lines.append("## Identity / WHOIS")
    lines.append("")
    if rdap.get("ok"):
        registrar = rdap.get("registrar") or {}
        rows = [
            ["Created", rdap.get("created")],
            ["Expires", rdap.get("expires")],
            ["Last changed", rdap.get("changed")],
            ["Re-registration", rdap.get("reregistration")],
            ["Registrar", registrar.get("name")],
            ["Registrar abuse", registrar.get("abuse_email")],
            ["Registrant", "**absent from the registry record**" if not rdap.get("registrant") else (rdap["registrant"].get("name") or "present")],
            ["EPP status", ", ".join(rdap.get("status") or []) or None],
            ["Nameservers", ", ".join(rdap.get("nameservers") or []) or None],
            ["DNSSEC (registry)", "signed" if rdap.get("dnssec_signed") else "unsigned"],
            ["Source", rdap.get("source")],
        ]
        lines.append(_table(["Field", "Value"], rows))
    else:
        lines.append(f"**Collection failed:** {rdap.get('error')}")
    lines.append("")

    # dns
    lines.append("## DNS posture")
    lines.append("")
    if dns.get("ok"):
        rows = [
            ["A", ", ".join(dns.get("a") or []) or None],
            ["AAAA", ", ".join(dns.get("aaaa") or []) or None],
            ["NS", ", ".join(dns.get("ns") or []) or None],
            ["MX", ", ".join(dns.get("mx") or []) or None],
            ["TXT", " · ".join(dns.get("txt") or []) or None],
            ["CAA", " · ".join(dns.get("caa") or []) or "**absent**"],
            ["DS / DNSSEC", ", ".join(dns.get("ds") or []) or "**absent**"],
            ["Wildcard", "present" if dns.get("wildcard") else ("absent" if dns.get("wildcard") is False else "unknown")],
            ["Provider (NS)", (dns.get("infrastructure") or {}).get("provider")],
        ]
        lines.append(_table(["Record", "Value"], rows))
    else:
        lines.append(f"**Collection failed:** {dns.get('error')}")
    lines.append("")

    # tls
    lines.append("## TLS metadata")
    lines.append("")
    if tls.get("ok"):
        leaf = tls.get("leaf") or {}
        cipher = tls.get("cipher") or {}
        rows = [
            ["Negotiated", f"{tls.get('protocol')} / {cipher.get('name')} ({cipher.get('bits')} bit)"],
            ["Subject", leaf.get("subject")],
            ["Issuer", leaf.get("issuer")],
            ["Validity", f"{leaf.get('not_before')} → {leaf.get('not_after')}"],
            ["Serial", leaf.get("serial")],
            ["SAN", ", ".join(leaf.get("san") or []) or None],
            ["Chain valid", "yes" if tls.get("chain_valid") else "no"],
            ["Protocols", " · ".join(
                f"{name}:{'yes' if ok else 'refused'}" for name, ok in (tls.get("protocols") or {}).items()
            )],
        ]
        lines.append(_table(["Field", "Value"], rows))
        if tls.get("chain"):
            lines.append("")
            lines.append("**Chain:** " + " → ".join(tls["chain"]))
    else:
        lines.append(f"**Collection failed:** {tls.get('error')}")
    lines.append("")

    # ct
    lines.append("## Certificate Transparency")
    lines.append("")
    if ct.get("ok"):
        top = list((ct.get("issuers") or {}).items())[:6]
        lines.append(f"- **{ct.get('count')}** certificates, first {ct.get('first_seen')}, last {ct.get('last_issued')}")
        if top:
            lines.append("- Issuers: " + " · ".join(f"{name} ×{count}" for name, count in top))
        names = ct.get("names") or []
        if names:
            preview = ", ".join(names[:20]) + (" …" if len(names) > 20 else "")
            lines.append(f"- Names ({len(names)}): {preview}")
    else:
        lines.append(f"**Collection failed:** {ct.get('error')}")
    lines.append("")

    # email
    lines.append("## Email authentication")
    lines.append("")
    if email.get("ok"):
        dmarc = email.get("dmarc") or {}
        rows = [
            ["MX", ", ".join(email.get("mx") or []) or "**none**"],
            ["SPF", email.get("spf") or "**absent**"],
            ["DMARC", dmarc.get("raw") or "**absent**"],
            ["DMARC reporting", f"rua={dmarc.get('rua', '—')} ruf={dmarc.get('ruf', '—')}" if dmarc else None],
            ["DKIM selectors", ", ".join((email.get("dkim_selectors") or {}).keys()) or "**none found**"],
            ["MTA-STS", email.get("mta_sts") or "**absent**"],
            ["TLS-RPT", email.get("tls_rpt") or "**absent**"],
        ]
        lines.append(_table(["Control", "State"], rows))
    else:
        lines.append(f"**Collection failed:** {email.get('error')}")
    lines.append("")

    # reputation
    lines.append("## Reputation")
    lines.append("")
    reps = []
    for key, label in (
        ("gsb", "Google Safe Browsing"),
        ("sucuri", "Sucuri"),
        ("spamhaus", "Spamhaus DBL"),
        ("tranco", "Tranco"),
        ("urlscan", "urlscan.io"),
        ("dnsfilter", "DNSFilter"),
    ):
        block = rep.get(key) or {}
        reps.append([label, _reputation_cell(key, block)])
    lines.append(_table(["Source", "Result"], reps))
    dnsfilter = rep.get("dnsfilter") or {}
    if dnsfilter.get("verdict") == "indeterminate":
        lines.append("")
        lines.append(f"> **DNSFilter:** {dnsfilter.get('reason')}.")
        if dnsfilter.get("sinkhole"):
            lines.append(f"> Sinkhole observed: `{dnsfilter['sinkhole']}`; headers: "
                         f"`{dnsfilter.get('sinkhole_headers')}`")
        lines.append(">")
        lines.append("> Read the categories with a token: "
                     "`curl -H \"Authorization: Token $DNSFILTER_API_KEY\" "
                     "\"https://api.dnsfilter.com/v1/domains/lookup?fqdn=" + domain + "\"`")
    lines.append("")

    # score
    lines.append("## Scam-risk score")
    lines.append("")
    rows = []
    for item in scored.get("criteria") or []:
        rows.append(
            [
                item.get("label"),
                item.get("weight"),
                item.get("score"),
                "; ".join(item.get("reasons") or []),
            ]
        )
    rows.append(["**Total**", f"**{scored.get('max', 100)}**", f"**{total}**", f"**{band.upper()}**"])
    lines.append(_table(["Criterion", "Weight", "Score", "Why"], rows))
    lines.append("")

    # findings
    lines.append("## Findings & fixes")
    lines.append("")
    if not findings:
        lines.append("No findings generated — every collected control passed.")
    for severity in ("P1", "P2", "P3"):
        group = [f for f in findings if f["severity"] == severity]
        if not group:
            continue
        lines.append(f"### {severity}")
        lines.append("")
        for finding in group:
            lines.append(f"**{finding['id']} — {finding['title']}**")
            if finding.get("evidence"):
                lines.append(f"- Evidence: {finding['evidence']}")
            if finding.get("fix"):
                lines.append(f"- Fix: {finding['fix']}")
            lines.append("")
    lines.append("")

    # content
    if content.get("signals") or content.get("payment_rails"):
        lines.append("## Content signals")
        lines.append("")
        lines.append(f"- Signals: {', '.join(content.get('signals') or []) or '—'}")
        lines.append(f"- Payment rails: {', '.join(content.get('payment_rails') or []) or '—'}")
        lines.append(f"- Note: {content.get('notes', '')}")
        lines.append("")

    lines.append("## Reproduction")
    lines.append("")
    lines.append("```bash")
    lines.append(f"navig domain-audit audit {domain} --json")
    lines.append(f"navig domain-audit show {domain}")
    lines.append("```")
    if paths:
        lines.append("")
        lines.append(f"_Stored:_ `{paths.get('json')}` · `{paths.get('markdown')}`")
    lines.append("")
    return "\n".join(lines)


def _whois_verdict(rdap: dict) -> str:
    if not rdap.get("ok"):
        return "unreadable"
    return "**total** — no registrant object" if not rdap.get("registrant") else "partial / published"


def _tls_verdict(tls: dict) -> str:
    if not tls.get("ok"):
        return "handshake failed"
    protocols = tls.get("protocols") or {}
    legacy = [name for name in ("TLSv1", "TLSv1.1") if protocols.get(name)]
    if legacy:
        return f"weak — {', '.join(legacy)} accepted"
    return f"{tls.get('protocol')} only-modern"


def _email_verdict(email: dict) -> str:
    dmarc = email.get("dmarc") or {}
    if not dmarc:
        return "**no DMARC**"
    policy = dmarc.get("p") or "none"
    return f"DMARC p={policy}" + (" (no reporting)" if not dmarc.get("rua") else "")


def _reputation_cell(key: str, block: dict) -> str:
    if block.get("ok") is False:
        return f"unreadable — {block.get('error')}"
    if key == "gsb":
        return "not listed" if block.get("listed") is False else "**LISTED**"
    if key == "sucuri":
        if block.get("blacklisted") is True:
            return "**blacklisted**"
        if block.get("blacklisted") is False:
            return "clean"
        return "no blacklist data"
    if key == "spamhaus":
        if block.get("truthful") is False:
            return f"inconclusive — {block.get('verdict')}"
        return "listed" if block.get("listed") else "not listed"
    if key == "tranco":
        return "ranked" if block.get("ranked") else "no rank (below top-1M)"
    if key == "urlscan":
        return f"{block.get('total', 0)} scan(s), malicious {block.get('malicious', 0)}"
    if key == "dnsfilter":
        verdict = block.get("verdict")
        return verdict if verdict != "indeterminate" else "**indeterminate** (see note)"
    return "unknown"
