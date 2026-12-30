"""Scam-risk rubric — data first, pure function second.

Eight criteria, weights sum to 100, every point traceable to evidence in the
report. The rubric is deliberately *not* a vendor score: it says what it looked
at and why it moved, so a disagreement becomes an argument about a specific
criterion instead of about a number.

Bands: 0-20 very low · 21-40 low · 41-60 moderate · 61-80 elevated · 81-100 high.
"""

from __future__ import annotations

from datetime import datetime, timezone

RUBRIC = [
    {
        "id": "transparency",
        "label": "Registrant transparency / attribution",
        "weight": 20,
        "why": "Who is accountable for the domain, and can they be reached without a court order?",
    },
    {
        "id": "age",
        "label": "Domain age & continuity",
        "weight": 15,
        "why": "Fresh domains with a short, broken history are the cheapest fraud infrastructure.",
    },
    {
        "id": "infra",
        "label": "Infrastructure reputation",
        "weight": 15,
        "why": "Shared hosting/CDN says nothing; dedicated bulletproof ranges say a lot.",
    },
    {
        "id": "tls",
        "label": "TLS posture",
        "weight": 10,
        "why": "A broken or deliberately weak TLS stack is both a risk and a tell.",
    },
    {
        "id": "email",
        "label": "Email authentication",
        "weight": 10,
        "why": "SPF + DMARC with reporting is what stops the domain's own name being spoofed.",
    },
    {
        "id": "dns",
        "label": "DNS hygiene",
        "weight": 10,
        "why": "DNSSEC and CAA are the only cryptographic backstops against hijack and misissuance.",
    },
    {
        "id": "reputation",
        "label": "Blocklist / reputation",
        "weight": 10,
        "why": "Independent engines that either flag the domain or have never seen it.",
    },
    {
        "id": "content",
        "label": "Content / business model",
        "weight": 10,
        "why": "Payment rails, currency promises and framing are what victims actually react to.",
    },
]

BANDS = [
    (0, 20, "very low"),
    (21, 40, "low"),
    (41, 60, "moderate"),
    (61, 80, "elevated"),
    (81, 100, "high"),
]


def band_for(total: int) -> str:
    for low, high, label in BANDS:
        if low <= total <= high:
            return label
    return "high" if total > 100 else "very low"


def _years_since(iso: str | None) -> float | None:
    if not iso:
        return None
    raw = iso.strip().replace("Z", "+00:00")
    try:
        then = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).days / 365.25


def _get(block: dict | None, *path, default=None):
    node = block
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


def evaluate(report: dict) -> dict:
    """Score a finished report. Pure: same input, same integers, no network."""
    rdap = report.get("rdap") or {}
    dns = report.get("dns") or {}
    tls = report.get("tls") or {}
    email = report.get("email") or {}
    rep = report.get("reputation") or {}
    headers = report.get("headers") or {}
    content = report.get("content") or {}

    criteria: list[dict] = []

    def add(cid: str, score: int, *reasons: str) -> None:
        meta = next(item for item in RUBRIC if item["id"] == cid)
        criteria.append(
            {
                "id": cid,
                "label": meta["label"],
                "weight": meta["weight"],
                "score": max(0, min(meta["weight"], int(score))),
                "reasons": [r for r in reasons if r],
            }
        )

    # A — transparency (20)
    registrant = rdap.get("registrant")
    if not registrant:
        add(
            "transparency",
            15,
            "registrant absent from RDAP and WHOIS — attribution needs legal process",
        )
    elif registrant.get("name") and registrant.get("email"):
        add("transparency", 5, "registrant published with a reachable contact")
    elif registrant.get("name"):
        add("transparency", 10, "registrant named but not directly reachable")
    else:
        add("transparency", 13, "registrant object present without identifying fields")

    # B — age & continuity (15)
    age = _years_since(rdap.get("created"))
    if age is None:
        add("age", 9, "creation date unavailable — age cannot be verified")
    elif age < 1:
        add("age", 14, f"registered {age:.1f} years ago")
    elif age < 3:
        add("age", 8, f"registered {age:.1f} years ago")
    elif age < 5:
        add("age", 4, f"registered {age:.1f} years ago")
    else:
        add("age", 2, f"registered {age:.1f} years ago")
    if rdap.get("status") and any("TransferProhibited" in s for s in rdap["status"]):
        criteria[-1]["reasons"].append("registrar transfer lock present (good)")

    # C — infrastructure (15)
    infra = (report.get("dns") or {}).get("infrastructure") or {}
    provider = (infra.get("provider") or "").lower()
    if provider == "cloudflare":
        add("infra", 3, "fronted by Cloudflare — shared anycast, no IP-level signal")
    elif provider:
        add("infra", 5, f"hosted on {infra.get('provider')}")
    else:
        add("infra", 7, "hosting provider not identified from NS/ASN")

    # D — TLS (10)
    proto = (tls.get("protocol") or "").upper()
    protocols = tls.get("protocols") or {}
    if not tls.get("ok", True):
        add("tls", 8, "TLS handshake failed")
    else:
        score = 1
        reasons = [f"negotiated {proto or 'unknown'}"]
        if protocols.get("TLSv1") or protocols.get("TLSv1.1"):
            score += 4
            reasons.append("legacy TLS 1.0/1.1 still accepted")
        if not tls.get("chain_valid", True):
            score += 3
            reasons.append("chain validation failed")
        hsts = (headers.get("security_headers") or {}).get("strict-transport-security")
        if not hsts:
            score += 2
            reasons.append("no HSTS")
        add("tls", score, *reasons)

    # E — email (10)
    if not email.get("mx"):
        add("email", 6, "no MX — domain does not receive mail")
    else:
        score = 0
        reasons = []
        if not email.get("spf"):
            score += 3
            reasons.append("no SPF")
        if not email.get("dmarc"):
            score += 5
            reasons.append("no DMARC")
        else:
            policy = (email.get("dmarc") or {}).get("p")
            if policy not in ("reject", "quarantine"):
                score += 3
                reasons.append(f"DMARC policy is p={policy or 'none'}")
            if not (email.get("dmarc") or {}).get("rua"):
                score += 1
                reasons.append("DMARC without rua — spoofing attempts invisible")
        if not email.get("dkim_selectors"):
            score += 1
            reasons.append("no DKIM selector found")
        if not email.get("mta_sts"):
            score += 1
            reasons.append("no MTA-STS")
        add("email", score, *(reasons or ["SPF + DMARC(reject) + DKIM present"]))

    # F — DNS hygiene (10)
    score = 0
    reasons = []
    if not dns.get("dnssec_signed"):
        score += 3
        reasons.append("DNSSEC unsigned")
    if not dns.get("caa"):
        score += 3
        reasons.append("no CAA — any CA may issue")
    if dns.get("wildcard"):
        score += 1
        reasons.append("wildcard DNS present")
    add("dns", score, *(reasons or ["DNSSEC signed and CAA constrained"]))

    # G — reputation (10)
    listed = (rep.get("gsb") or {}).get("listed")
    sucuri_hits = (rep.get("sucuri") or {}).get("blacklisted")
    if listed is True or sucuri_hits is True:
        add("reputation", 10, "listed by a reputation engine")
    else:
        unknowns = 0
        if (rep.get("gsb") or {}).get("ok") is False:
            unknowns += 1
        if (rep.get("sucuri") or {}).get("ok") is False:
            unknowns += 1
        if unknowns:
            add("reputation", 5, f"{unknowns} reputation engine(s) unreadable")
        else:
            add("reputation", 2, "not listed where measurable")

    # H — content / business model (10)
    signals = content.get("signals") or []
    score = 5
    reasons = ["framing judged from page metadata only"]
    if content.get("payment_rails"):
        score -= 1
        reasons.append("recognised payment rails present")
    for signal in signals:
        if signal in ("crypto_payment", "guaranteed_returns", "urgency_pressure"):
            score += 3
            reasons.append(f"signal: {signal}")
        elif signal in ("invite_only", "community_currency", "parallel_society"):
            score += 1
            reasons.append(f"signal: {signal}")
    add("content", score, *reasons)

    total = sum(item["score"] for item in criteria)
    return {
        "total": total,
        "max": sum(item["weight"] for item in criteria),
        "band": band_for(total),
        "criteria": criteria,
    }


def explain() -> list[dict]:
    """The rubric as data, for `navig domain-audit explain` and docs."""
    return [dict(item) for item in RUBRIC]
