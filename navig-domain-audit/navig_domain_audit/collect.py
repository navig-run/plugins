"""Collectors — one function per evidence family, each returns a plain dict.

Contract: a collector never raises for *evidence* reasons. It returns
``{"ok": True, ...}`` with normalised fields, or ``{"ok": False, "error": "..."}``
when its transport failed. The orchestrator keeps going: a dead crt.sh must not
cost you the TLS verdict.

Normalised shapes (consumed by :mod:`navig_domain_audit.score` and
:mod:`navig_domain_audit.report`):

``rdap``      created, expires, changed, status[], nameservers[], registrar{},
              registrant|None, dnssec_signed, source
``dns``       records{type: {status, data}}, mx[], txt[], caa[], ns[], a[], aaaa[],
              dnssec_signed, wildcard, infrastructure{provider}
``tls``       protocol, cipher{name,bits}, protocols{TLSv1:bool,...}, leaf{},
              chain[], chain_valid, error?
``ct``        count, issuers{}, names[], first_seen, last_issued
``email``     mx[], spf, dmarc{raw,p,rua,ruf,...}, dkim_selectors{}, mta_sts,
              tls_rpt
``reputation``gsb{}, sucuri{}, tranco{}, spamhaus{}, dnsfilter{}, urlscan{}
``headers``   https{status,headers,url}, http{...}, security_headers{},
              title, description
``content``   signals[], payment_rails[], notes
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import ssl
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from .net import (
    NetError,
    doh_query,
    http_json,
    http_request,
    udp_dns,
    whois,
)

__all__ = [
    "collect_rdap",
    "collect_dns",
    "collect_tls",
    "collect_ct",
    "collect_email",
    "collect_reputation",
    "collect_headers",
    "sweep_subdomains",
    "normalise_domain",
]


# ── helpers ───────────────────────────────────────────────────────────────────


def normalise_domain(value: str) -> str:
    """`https://Example.COM/path` → `example.com`. IDNA-safe, no trailing dot."""
    raw = (value or "").strip().lower()
    raw = re.sub(r"^[a-z][a-z0-9+.-]*://", "", raw)
    raw = raw.split("/", 1)[0].split("?", 1)[0].split("@", 1)[-1]
    raw = raw.split(":", 1)[0].rstrip(".")
    if not raw or "." not in raw:
        raise ValueError(f"not a domain: {value!r}")
    try:
        return raw.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError(f"not a valid IDN: {value!r} ({exc})") from exc


def _tld(domain: str) -> str:
    return domain.rsplit(".", 1)[-1].lower()


def _vcard(entity: dict, field: str):
    card = entity.get("vcardArray") or []
    if len(card) < 2:
        return None
    for item in card[1]:
        if isinstance(item, list) and item and item[0] == field and len(item) > 3:
            value = item[3]
            if isinstance(value, list):
                value = ", ".join(str(part) for part in value if part)
            return value or None
    return None


def _entity_by_role(entities: list, *roles: str) -> dict | None:
    for entity in entities or []:
        if set(roles) & set(entity.get("roles") or []):
            return entity
    return None


# ── RDAP / WHOIS ─────────────────────────────────────────────────────────────


def _rdap_base(tld: str, timeout: float) -> str | None:
    data = http_json("https://data.iana.org/rdap/dns.json", timeout=timeout)["json"]
    for tlds, urls in data.get("services") or []:
        if tld in [str(item).lower() for item in tlds] and urls:
            return str(urls[0])
    return None


def _parse_whois_text(text: str) -> dict:
    """Last-resort parse for registries whose WHOIS is the only channel."""
    fields: dict[str, list[str]] = {}
    for line in text.splitlines():
        if ":" not in line or line.startswith(("%", ">>>", "#")):
            continue
        key, _, value = line.partition(":")
        fields.setdefault(key.strip().lower(), []).append(value.strip())

    def first(*names):
        for name in names:
            if fields.get(name):
                return fields[name][0]
        return None

    statuses = [
        item.split()[0]
        for item in (fields.get("domain status") or [])
        if item.strip()
    ]
    return {
        "ok": True,
        "source": "whois43",
        "created": first("creation date", "created"),
        "expires": first("registry expiry date", "registrar registration expiration date", "expiry date"),
        "changed": first("updated date"),
        "status": statuses,
        "nameservers": fields.get("name server") or [],
        "dnssec_signed": (first("dnssec") or "").lower().startswith("signed"),
        "registrar": {
            "name": first("registrar"),
            "abuse_email": first("registrar abuse contact email"),
            "country": first("registrar country"),
        },
        "registrant": (
            {
                "name": first("registrant name", "registrant organization"),
                "org": first("registrant organization"),
                "email": first("registrant email"),
                "country": first("registrant country"),
            }
            if first("registrant name", "registrant organization", "registrant email")
            else None
        ),
    }


def collect_rdap(domain: str, *, timeout: float = 12.0) -> dict:
    """Registry truth: RDAP if the TLD publishes it, raw WHOIS:43 otherwise."""
    tld = _tld(domain)
    try:
        base = _rdap_base(tld, timeout)
        if base:
            payload = http_json(f"{base.rstrip('/')}/domain/{domain}", timeout=timeout)["json"]
            events = {e.get("eventAction"): e.get("eventDate") for e in payload.get("events") or []}
            entities = payload.get("entities") or []
            registrar_entity = _entity_by_role(entities, "registrar")
            abuse_entity = _entity_by_role(
                (registrar_entity or {}).get("entities") or [], "abuse"
            )
            registrant_entity = _entity_by_role(entities, "registrant")
            registrar = {}
            if registrar_entity:
                registrar = {
                    "name": _vcard(registrar_entity, "fn"),
                    "email": _vcard(registrar_entity, "email"),
                    "country": _vcard(registrar_entity, "adr"),
                    "handle": registrar_entity.get("handle"),
                }
                if abuse_entity:
                    registrar["abuse_email"] = _vcard(abuse_entity, "email")
            registrant = None
            if registrant_entity:
                registrant = {
                    "name": _vcard(registrant_entity, "fn"),
                    "org": _vcard(registrant_entity, "org"),
                    "email": _vcard(registrant_entity, "email"),
                    "country": _vcard(registrant_entity, "adr"),
                    "handle": registrant_entity.get("handle"),
                }
            return {
                "ok": True,
                "source": "rdap",
                "handle": payload.get("handle"),
                "created": events.get("registration"),
                "expires": events.get("expiration"),
                "changed": events.get("last changed"),
                "reregistration": events.get("reregistration"),
                "last_update": events.get("last update of RDAP database"),
                "status": payload.get("status") or [],
                "nameservers": [
                    ns.get("ldhName")
                    for ns in payload.get("nameservers") or []
                    if ns.get("ldhName")
                ],
                "dnssec_signed": bool((payload.get("secureDNS") or {}).get("delegationSigned")),
                "registrar": registrar,
                "registrant": registrant,
                "entities_seen": [
                    {"roles": e.get("roles"), "handle": e.get("handle")}
                    for e in entities
                ],
                "raw_url": f"{base.rstrip('/')}/domain/{domain}",
            }
    except (NetError, ValueError) as exc:
        rdap_error = str(exc)
    else:  # pragma: no cover — base missing
        rdap_error = f"no RDAP service for .{tld}"

    try:
        text = whois(f"whois.nic.{tld}", domain, timeout=timeout)
    except NetError as exc:
        return {"ok": False, "error": f"{rdap_error}; whois fallback failed: {exc}"}
    parsed = _parse_whois_text(text)
    parsed["rdap_error"] = rdap_error
    parsed["raw_excerpt"] = text[:1200]
    return parsed


# ── DNS ──────────────────────────────────────────────────────────────────────


def collect_dns(domain: str, *, timeout: float = 10.0) -> dict:
    """Record matrix over DoH + wildcard probe + provider inference."""
    records: dict[str, dict] = {}
    for rtype in ("A", "AAAA", "NS", "SOA", "MX", "TXT", "CAA", "DS"):
        try:
            records[rtype] = doh_query(domain, rtype, timeout=timeout)
        except NetError as exc:
            records[rtype] = {"status": "ERROR", "data": [], "error": str(exc)}

    def data(rtype: str) -> list[str]:
        return [item for item in records.get(rtype, {}).get("data") or [] if item]

    ns = data("NS")
    provider = ""
    if any("cloudflare.com" in item.lower() for item in ns):
        provider = "Cloudflare"
    elif any("awsdns" in item.lower() for item in ns):
        provider = "AWS Route 53"
    elif any("azure-dns" in item.lower() for item in ns):
        provider = "Azure DNS"
    elif any("googledomains" in item.lower() or "google.com" in item.lower() for item in ns):
        provider = "Google Cloud DNS"
    elif ns:
        provider = ns[0].rstrip(".")

    probe_label = f"wildcard-probe-{int(time.time()) % 100000}.{domain}"
    try:
        probe = doh_query(probe_label, "A", timeout=timeout)
        wildcard = probe["status"] == "NOERROR" and bool(probe["data"])
    except NetError:
        wildcard = None

    txt = [item.strip('"') for item in data("TXT")]
    return {
        "ok": True,
        "records": records,
        "a": data("A"),
        "aaaa": data("AAAA"),
        "ns": ns,
        "mx": data("MX"),
        "txt": txt,
        "caa": data("CAA"),
        "ds": data("DS"),
        "soa": data("SOA"),
        "dnssec_signed": bool(data("DS")),
        "wildcard": wildcard,
        "infrastructure": {"provider": provider},
        "resolver": "cloudflare-doh",
    }


def sweep_subdomains(names: list[str], *, timeout: float = 10.0, limit: int = 60) -> dict:
    """Resolve CT names concurrently: which exist, which are NXDOMAIN, which dangle."""
    unique = sorted({name.lstrip("*.").lower() for name in names if name})[:limit]

    def one(name: str) -> tuple[str, str, list[str]]:
        try:
            res = doh_query(name, "A", timeout=timeout)
        except NetError as exc:
            return name, f"ERROR: {exc}", []
        if res["status"] == "NXDOMAIN":
            return name, "NXDOMAIN", []
        if res["status"] == "NOERROR" and res["data"]:
            return name, "RESOLVES", res["data"]
        return name, res["status"], []

    resolved: dict[str, list[str]] = {}
    missing: list[str] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, state, ips in pool.map(one, unique):
            if state == "RESOLVES":
                resolved[name] = ips
            elif state == "NXDOMAIN":
                missing.append(name)
    return {
        "ok": True,
        "checked": len(unique),
        "resolved": resolved,
        "nxdomain": missing,
        "dangling_candidates": [],  # no CNAME chase yet — see README "not yet collected"
    }


# ── TLS ──────────────────────────────────────────────────────────────────────


def _flatten_name_tuple(value) -> str:
    parts: list[str] = []
    for rdn in value or ():
        for key, val in rdn:
            parts.append(f"{key}={val}")
    return ", ".join(parts)


def _supports(host: str, version, *, timeout: float = 8.0) -> bool:
    ctx = ssl.create_default_context()
    try:
        ctx.minimum_version = version
        ctx.maximum_version = version
    except (ValueError, ssl.SSLError, AttributeError):
        return False
    try:
        with socket.create_connection((host, 443), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host):
                return True
    except Exception:  # noqa: BLE001 — "refused" is the answer we want
        return False


def _openssl_chain(host: str) -> list[str]:
    binary = shutil.which("openssl")
    if not binary:
        return []
    try:
        proc = subprocess.run(  # noqa: S603 — fixed argv, no shell
            [binary, "s_client", "-connect", f"{host}:443", "-servername", host, "-showcerts"],
            input=b"",
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    subjects = re.findall(r"s:\s*(.+)", proc.stdout.decode("utf-8", "replace"))
    issuers = re.findall(r"i:\s*(.+)", proc.stdout.decode("utf-8", "replace"))
    return [
        f"subject={subjects[i].strip()} | issuer={issuers[i].strip() if i < len(issuers) else '?'}"
        for i in range(len(subjects))
    ]


def collect_tls(host: str, *, timeout: float = 10.0) -> dict:
    """Leaf, negotiated parameters, chain and per-version acceptance."""
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((host, 443), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ss:
                cert = ss.getpeercert() or {}
                cipher = ss.cipher() or ("", "", 0)
                protocol = ss.version()
                # The context verified the chain; a handshake that reached this
                # point is a valid chain. Failures are reported by the outer except.
                chain_valid = True
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"TLS handshake failed: {exc}"}

    versions = {}
    for label, attr in (
        ("TLSv1", "TLSv1"),
        ("TLSv1.1", "TLSv1_1"),
        ("TLSv1.2", "TLSv1_2"),
        ("TLSv1.3", "TLSv1_3"),
    ):
        version = getattr(ssl.TLSVersion, attr, None)
        versions[label] = bool(version) and _supports(host, version, timeout=timeout)

    leaf = {
        "subject": _flatten_name_tuple(cert.get("subject")),
        "issuer": _flatten_name_tuple(cert.get("issuer")),
        "serial": cert.get("serialNumber"),
        "not_before": cert.get("notBefore"),
        "not_after": cert.get("notAfter"),
        "san": [value for kind, value in cert.get("subjectAltName") or ()],
        "version": cert.get("version"),
    }
    return {
        "ok": True,
        "host": host,
        "protocol": protocol,
        "cipher": {"name": cipher[0], "protocol": cipher[1], "bits": cipher[2]},
        "protocols": versions,
        "leaf": leaf,
        "chain": _openssl_chain(host),
        "chain_valid": chain_valid,
        "openssl": ssl.OPENSSL_VERSION,
    }


# ── Certificate Transparency ─────────────────────────────────────────────────


def collect_ct(domain: str, *, timeout: float = 45.0) -> dict:
    res = http_request(f"https://crt.sh/?q={domain}&output=json", timeout=timeout)
    if res["status"] != 200:
        return {"ok": False, "error": f"crt.sh returned HTTP {res['status']}"}
    try:
        rows = json.loads(res["body"].decode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"crt.sh returned non-JSON: {exc}"}
    if not isinstance(rows, list):
        return {"ok": False, "error": "crt.sh returned an unexpected shape"}

    issuers: dict[str, int] = {}
    names: set[str] = set()
    first = None
    last = None
    for row in rows:
        issuer = str(row.get("issuer_name") or "")
        issuers[issuer] = issuers.get(issuer, 0) + 1
        for name in str(row.get("name_value") or "").splitlines():
            cleaned = name.strip().lower()
            if cleaned:
                names.add(cleaned)
        not_before = str(row.get("not_before") or "")
        if not_before:
            first = not_before if first is None or not_before < first else first
            last = not_before if last is None or not_before > last else last
    return {
        "ok": True,
        "count": len(rows),
        "issuers": dict(sorted(issuers.items(), key=lambda kv: kv[1], reverse=True)),
        "names": sorted(names),
        "first_seen": first,
        "last_issued": last,
        "source": "crt.sh",
    }


# ── email authentication ─────────────────────────────────────────────────────


def _parse_dmarc(raw: str) -> dict:
    tags: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" in part:
            key, _, value = part.partition("=")
            tags[key.strip().lower()] = value.strip()
    return {"raw": raw, **tags}


def collect_email(domain: str, *, timeout: float = 10.0) -> dict:
    def txt(name: str) -> list[str]:
        try:
            return [item.strip('"') for item in doh_query(name, "TXT", timeout=timeout)["data"]]
        except NetError:
            return []

    apex = txt(domain)
    spf = next((item for item in apex if item.lower().startswith("v=spf1")), None)
    dmarc_raw = next((item for item in txt(f"_dmarc.{domain}") if item.lower().startswith("v=dmarc1")), None)
    selectors = (
        "default",
        "google",
        "resend",
        "s1",
        "k1",
        "cf2024-1",
        "mailchimp",
        "sendgrid",
        "postmark",
        "amazonses",
        "dkim",
    )
    dkim = {}
    for selector in selectors:
        found = txt(f"{selector}._domainkey.{domain}")
        if any("p=" in item for item in found):
            dkim[selector] = found[0][:120]
    mta_sts = txt(f"_mta-sts.{domain}")
    tls_rpt = txt(f"_smtp._tls.{domain}")
    try:
        mx = doh_query(domain, "MX", timeout=timeout)["data"]
    except NetError:
        mx = []
    return {
        "ok": True,
        "mx": mx,
        "spf": spf,
        "dmarc": _parse_dmarc(dmarc_raw) if dmarc_raw else None,
        "dkim_selectors": dkim,
        "mta_sts": mta_sts[0] if mta_sts else None,
        "tls_rpt": tls_rpt[0] if tls_rpt else None,
        "apex_txt": apex,
    }


# ── reputation ───────────────────────────────────────────────────────────────


def _gsb(domain: str, timeout: float) -> dict:
    url = (
        "https://transparencyreport.google.com/transparencyreport/api/v3/safebrowsing/status"
        f"?site={domain}"
    )
    res = http_request(url, timeout=timeout)
    text = res["body"].decode("utf-8", "replace").strip()
    text = text.lstrip(")]}'").strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"unexpected GSB payload: {exc}"}
    row = payload[0] if isinstance(payload, list) and payload else []
    flags = [bool(item) for item in row[2:7]] if isinstance(row, list) else []
    return {
        "ok": True,
        "listed": any(flags),
        "flags": flags,
        "snapshot_ts": row[7] if isinstance(row, list) and len(row) > 7 else None,
        "source": "gsb-transparency",
    }


def _sucuri(domain: str, timeout: float) -> dict:
    data = http_json(f"https://sitecheck.sucuri.net/api/v3/?scan={domain}", timeout=timeout)["json"]
    blacklisting = data.get("blacklisting")
    malware = data.get("malware")
    return {
        "ok": True,
        "blacklisted": bool(blacklisting) if blacklisting is not None else None,
        "malware": bool(malware) if malware is not None else None,
        "scan_date": (data.get("scan") or {}).get("last_scan"),
        "db_date": (data.get("scan") or {}).get("db_date"),
        "source": "sucuri-sitecheck-v3",
    }


def _tranco(domain: str, timeout: float) -> dict:
    data = http_json(f"https://tranco-list.eu/api/ranks/domain/{domain}", timeout=timeout)["json"]
    ranks = data.get("ranks") or []
    return {"ok": True, "ranked": bool(ranks), "ranks": ranks[:5], "source": "tranco"}


def _spamhaus(domain: str, timeout: float) -> dict:
    codes = {
        "127.0.1.2": "spam domain",
        "127.0.1.4": "phishing",
        "127.0.1.5": "malware",
        "127.0.1.6": "botnet C&C",
        "127.0.1.102": "abused legit spam",
        "127.0.1.103": "abused legit redirected",
        "127.0.1.104": "abused legit phishing",
        "127.0.1.105": "abused legit malware",
        "127.0.1.106": "abused legit botnet C&C",
        "127.255.255.252": "typing error",
        "127.255.255.254": "query refused (public resolver)",
        "127.255.255.255": "query blocked",
    }
    try:
        res = doh_query(f"{domain}.dbl.spamhaus.org", "A", timeout=timeout)
    except NetError as exc:
        return {"ok": False, "error": str(exc)}
    ips = res["data"]
    if not ips:
        return {"ok": True, "listed": False, "source": "spamhaus-dbl"}
    code = ips[0]
    verdict = codes.get(code, "listed")
    return {
        "ok": True,
        "listed": code.startswith("127.0.1."),
        "code": code,
        "verdict": verdict,
        "truthful": not code.startswith("127.255."),
        "source": "spamhaus-dbl",
    }


DNSFILTER_SERVERS = ("103.247.36.36", "103.247.37.37")
DNSFILTER_CONTROL = "example.com"
DNSFILTER_CONTROL_BAD = "malware.testing.google.test"


def _dnsfilter(domain: str, timeout: float) -> dict:
    """Tri-state, honestly: block / clean / indeterminate.

    A DNSFilter public resolver answers *every* name with the same sinkhole when
    the querying source is not mapped to a customer deployment — so the only
    defensible check is differential: target vs a benign control vs a known-bad
    control. Identical answers across all three mean the resolver told us nothing.
    """
    answers = {}
    for label, name in (
        ("target", domain),
        ("control_benign", DNSFILTER_CONTROL),
        ("control_bad", DNSFILTER_CONTROL_BAD),
    ):
        try:
            answers[label] = udp_dns(DNSFILTER_SERVERS[0], name, timeout=min(timeout, 4.0))["answers"]
        except NetError as exc:
            answers[label] = []
            answers[f"{label}_error"] = str(exc)

    target = answers.get("target") or []
    benign = answers.get("control_benign") or []
    bad = answers.get("control_bad") or []
    sinkholed = bool(target) and target == benign == bad and len(set(target)) == 1

    result = {
        "ok": True,
        "resolver": DNSFILTER_SERVERS[0],
        "answers": {k: v for k, v in answers.items() if not k.endswith("_error")},
        "verdict": "indeterminate",
        "reason": "",
        "source": "dnsfilter-resolver",
    }
    if sinkholed:
        result["reason"] = (
            "the resolver answered the same IP for the target, a benign control and a "
            "known-bad control — the querying source is not mapped to a deployment, so "
            "no category or block verdict can be derived"
        )
        result["sinkhole"] = target[0]
        try:
            probe = http_request(
                f"http://{target[0]}/", timeout=min(timeout, 8.0), headers={"Host": domain}
            )
            result["sinkhole_headers"] = {
                key: probe["headers"].get(key)
                for key in ("x-page-type", "x-deployment-type", "x-api-url", "server")
                if probe["headers"].get(key)
            }
        except NetError:
            pass
        return result

    if bad and bad != benign:
        if target and target == bad:
            result["verdict"] = "blocked"
            result["reason"] = "target resolves like the known-bad control"
        elif target:
            result["verdict"] = "clean"
            result["reason"] = "target resolves independently of the known-bad control"
    return result


def _urlscan(domain: str, timeout: float) -> dict:
    try:
        data = http_json(
            f"https://urlscan.io/api/v1/search/?q=domain%3A{domain}&size=1", timeout=timeout
        )["json"]
    except NetError as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "total": data.get("total"),
        "malicious": sum(
            1 for r in (data.get("results") or []) if (r.get("verdict") or {}).get("malicious")
        ),
        "source": "urlscan",
    }


def collect_reputation(domain: str, *, timeout: float = 15.0) -> dict:
    result: dict[str, dict] = {}
    for key, fn in (
        ("gsb", _gsb),
        ("sucuri", _sucuri),
        ("tranco", _tranco),
        ("spamhaus", _spamhaus),
        ("dnsfilter", _dnsfilter),
        ("urlscan", _urlscan),
    ):
        try:
            result[key] = fn(domain, timeout)
        except (NetError, ValueError, KeyError) as exc:
            result[key] = {"ok": False, "error": str(exc)}
    result["ok"] = True
    return result


# ── HTTP headers & content ──────────────────────────────────────────────────

SECURITY_HEADERS = (
    "strict-transport-security",
    "content-security-policy",
    "content-security-policy-report-only",
    "x-content-type-options",
    "x-frame-options",
    "referrer-policy",
    "permissions-policy",
    "cross-origin-opener-policy",
)

TEXT_HEADERS = {
    "title": re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S),
    "description": re.compile(
        r'<meta[^>]+(?:name|property)=["\'](?:og:)?description["\'][^>]+content=["\'](.*?)["\']',
        re.I | re.S,
    ),
}


def collect_headers(domain: str, *, timeout: float = 15.0) -> dict:
    try:
        https = http_request(
            f"https://{domain}/", timeout=timeout, headers={"Accept": "text/html,*/*"}
        )
    except NetError as exc:
        https = {"error": str(exc), "headers": {}, "status": None, "body": b"", "url": ""}
    try:
        http = http_request(f"http://{domain}/", timeout=timeout)
    except NetError as exc:
        http = {"error": str(exc), "headers": {}, "status": None, "body": b"", "url": ""}

    body = https.get("body") or b""
    html = body[:400_000].decode("utf-8", "replace")
    title = None
    description = None
    for key, pattern in TEXT_HEADERS.items():
        match = pattern.search(html)
        value = re.sub(r"\s+", " ", match.group(1)).strip() if match else None
        if key == "title":
            title = value
        else:
            description = value

    present = {name: https["headers"].get(name) for name in SECURITY_HEADERS if https["headers"].get(name)}
    return {
        "ok": bool(https.get("status")),
        "https": {
            "status": https.get("status"),
            "url": https.get("url"),
            "headers": https["headers"],
            "error": https.get("error"),
        },
        "http": {
            "status": http.get("status"),
            "url": http.get("url"),
            "location": http["headers"].get("location"),
            "error": http.get("error"),
        },
        "security_headers": present,
        "title": title,
        "description": description,
        "html_bytes": len(body),
        # Kept for collect_content so the page is fetched once, not twice.
        "html_head": html[:200_000],
    }


def collect_content(headers: dict) -> dict:
    """Cheap, honest signals from the page — never a verdict on its own."""
    html = str(headers.get("html_head") or "").lower()

    text = f"{headers.get('title') or ''} {headers.get('description') or ''} {html}".lower()
    signals: list[str] = []
    rails: list[str] = []
    for marker, label in (
        ("stripe.com", "Stripe"),
        ("js.stripe.com", "Stripe"),
        ("paddle", "Paddle"),
        ("paypal", "PayPal"),
        ("coinbase", "Coinbase"),
        ("metamask", "MetaMask"),
        ("nowpayments", "NOWPayments"),
    ):
        if marker in text and label not in rails:
            rails.append(label)
    if any(label in ("Coinbase", "MetaMask", "NOWPayments") for label in rails):
        signals.append("crypto_payment")
    if "guaranteed" in text and "return" in text:
        signals.append("guaranteed_returns")
    if "invite" in text or "invitation" in text:
        signals.append("invite_only")
    if "community currency" in text or " earn " in text and "currency" in text:
        signals.append("community_currency")
    if "civic layer" in text or "parallel" in text and "society" in text:
        signals.append("parallel_society")
    return {
        "ok": True,
        "signals": sorted(set(signals)),
        "payment_rails": rails,
        "notes": "signals are keyword-derived from title, description and page HTML",
    }
