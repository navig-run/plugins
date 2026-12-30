"""DevNet lookup engine — DNS, WHOIS and SSL/TLS inspection.

Pure, standalone functions (no navig import): the CLI, the agent tools and any
future deck route all call these. DNS uses dnspython when present (MX/TXT/NS/…),
falling back to the stdlib resolver for A/AAAA so the package still answers with
no extra dependency. WHOIS and SSL are stdlib-only.

Everything here is READ-ONLY — it resolves names and reads a server's own
certificate. Nothing sends a payload or mutates a target.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import ssl
from datetime import datetime, timezone
from typing import Any

from navig_sdk.ssrf import SsrfPolicy, check_url, policy_from_config

# A hostname/domain label the lookups accept. Deliberately strict: these values
# reach socket calls and (for DNS) a subprocess/resolver, so an unvalidated
# string is an injection surface. No scheme, no path, no spaces.
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([A-Za-z0-9_-]{1,63}\.)*[A-Za-z0-9_-]{1,63}$")
_RESOLVER_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,253}$")

#: DNS record types the lookup will accept (upper-cased before the check).
DNS_RECORD_TYPES = ("A", "AAAA", "MX", "TXT", "NS", "CNAME", "SOA", "CAA", "PTR", "SRV")


class LookupError(ValueError):
    """A lookup input was rejected, or a lookup could not be completed."""


def clean_domain(value: str) -> str:
    """Normalise and validate a hostname; raise :class:`LookupError` if invalid.

    Strips a scheme and anything from the first ``/``, lower-cases, and checks
    the label grammar — so ``https://Example.com/path`` becomes ``example.com``
    and ``a; rm -rf`` is refused before it can reach a socket or subprocess.
    """
    s = (value or "").strip()
    if "://" in s:
        s = s.split("://", 1)[1]
    s = s.split("/", 1)[0].split("@")[-1].strip().rstrip(".").lower()
    if not s or not _DOMAIN_RE.match(s):
        raise LookupError(f"invalid domain/host: {value!r}")
    return s


def dns_lookup(
    domain: str, record_type: str = "A", resolver: str | None = None
) -> dict[str, Any]:
    """Resolve *record_type* for *domain*. Returns
    ``{domain, type, records: [...], resolver?, engine}``.

    ``engine`` is ``"dnspython"`` for the full record set, or ``"stdlib"`` for the
    A/AAAA fallback when dnspython is not installed (and a non-address type was
    asked for → :class:`LookupError`, since the stdlib cannot answer it).
    """
    rtype = (record_type or "A").strip().upper()
    if rtype not in DNS_RECORD_TYPES:
        raise LookupError(f"unsupported record type {record_type!r}")
    # A PTR for an IP address is a reverse lookup: query ``<ip>.in-addr.arpa.``
    # (or ``ip6.arpa.``), not the literal name ``8.8.8.8.``.
    query_name: Any = None
    if rtype == "PTR":
        try:
            ip = ipaddress.ip_address((domain or "").strip())
        except ValueError:
            ip = None
        if ip is not None:
            domain = str(ip)
            try:
                import dns.reversename  # type: ignore

                query_name = dns.reversename.from_address(domain)
            except ImportError:
                pass  # no dnspython — the ImportError path below refuses PTR anyway
    if query_name is None:
        domain = clean_domain(domain)
    if resolver is not None:
        resolver = resolver.strip()
        if not _RESOLVER_RE.match(resolver):
            raise LookupError(f"invalid resolver: {resolver!r}")

    try:
        import dns.resolver  # type: ignore

        res = dns.resolver.Resolver()
        if resolver:
            res.nameservers = [socket.gethostbyname(resolver)]
        answers = res.resolve(
            query_name if query_name is not None else domain, rtype,
            raise_on_no_answer=False,
        )
        records = [r.to_text() for r in answers] if answers.rrset is not None else []
        out: dict[str, Any] = {
            "domain": domain, "type": rtype, "records": records, "engine": "dnspython",
        }
        if resolver:
            out["resolver"] = resolver
        return out
    except ImportError:
        # No dnspython — the stdlib resolver only does address records.
        if rtype not in ("A", "AAAA"):
            raise LookupError(
                f"{rtype} records need dnspython (pip install dnspython); "
                "stdlib fallback only resolves A/AAAA"
            ) from None
        family = socket.AF_INET if rtype == "A" else socket.AF_INET6
        infos = socket.getaddrinfo(domain, None, family)
        records = sorted({str(i[4][0]) for i in infos})
        return {"domain": domain, "type": rtype, "records": records, "engine": "stdlib"}


def _whois_query(server: str, domain: str, timeout: float = 6.0) -> str:
    with socket.create_connection((server, 43), timeout=timeout) as s:
        s.sendall((domain + "\r\n").encode())
        data = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
            if len(data) > 65536:
                break
    return data.decode(errors="replace")


def whois_lookup(domain: str) -> dict[str, Any]:
    """Bare-TCP WHOIS (no system ``whois`` binary needed). Queries IANA, then
    follows one ``refer:`` to the TLD registry. Returns
    ``{domain, server, raw}`` (raw capped at 32 KiB)."""
    domain = clean_domain(domain)
    raw = _whois_query("whois.iana.org", domain)
    server = "whois.iana.org"
    refer = next(
        (ln.split(":", 1)[1].strip()
         for ln in raw.splitlines() if ln.lower().startswith("refer:")),
        None,
    )
    if refer and _RESOLVER_RE.match(refer):
        try:
            raw = _whois_query(refer, domain)
            server = refer
        except OSError:
            pass  # referral unreachable — keep the IANA answer
    return {"domain": domain, "server": server, "raw": raw[:32768]}


def _decode_der_cert(der: bytes) -> dict[str, Any]:
    """Decode a DER certificate into the ``getpeercert()`` dict shape (stdlib only)."""
    import os
    import tempfile

    decode = getattr(getattr(ssl, "_ssl", None), "_test_decode_cert", None)
    if decode is None:  # pragma: no cover — every supported CPython has it
        return {}
    fd, path = tempfile.mkstemp(suffix=".pem")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(ssl.DER_cert_to_PEM_cert(der))
        return decode(path) or {}
    finally:
        os.unlink(path)


def _fetch_peer_cert(host: str, port: int) -> dict[str, Any]:
    """Blocking TLS handshake → the leaf cert dict. The network seam (tests patch it).

    A certificate that fails verification (expired, self-signed, untrusted,
    hostname mismatch) is exactly what this diagnostic must report, so on a
    verification failure the leaf is re-read over an UNVERIFIED handshake and the
    dict carries ``verify_error`` with the reason."""
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=6) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                return ssock.getpeercert() or {}
    except ssl.SSLCertVerificationError as exc:
        verify_error = exc.verify_message or str(exc)
    raw = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    raw.check_hostname = False
    raw.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=6) as sock:
        with raw.wrap_socket(sock, server_hostname=host) as ssock:
            der = ssock.getpeercert(binary_form=True)
    cert = _decode_der_cert(der) if der else {}
    cert["verify_error"] = verify_error
    return cert


def ssl_inspect(host: str, port: int = 443, *, allow_private: bool = False) -> dict[str, Any]:
    """Read a server's TLS leaf certificate. Returns
    ``{host, port, common_name, issuer, not_before, not_after, days_left, san,
    verified, verify_error}`` — an expired/untrusted/mismatched certificate is
    still reported, with ``verified`` False and the reason in ``verify_error``.

    The host is resolved and SSRF-checked before any connect: a loopback,
    private, link-local or metadata address raises ``SsrfBlockedError`` unless
    *allow_private* (the agent tool passes the model's opt-in; the CLI, typed by
    the operator, allows it). A blocking connect + handshake — a caller on an
    event loop must offload it (``asyncio.to_thread``)."""
    host = clean_domain(host)
    if not (0 < int(port) < 65536):
        raise LookupError(f"invalid port: {port!r}")
    policy = SsrfPolicy(allow_private_network=True) if allow_private else policy_from_config()
    check_url(f"https://{host}:{int(port)}/", policy)
    cert = _fetch_peer_cert(host, int(port))
    subject = dict(x[0] for x in cert.get("subject", []))
    issuer = dict(x[0] for x in cert.get("issuer", []))
    san = [v for k, v in cert.get("subjectAltName", []) if k == "DNS"]
    not_after = cert.get("notAfter", "")
    days_left: int | None = None
    try:
        exp = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(
            tzinfo=timezone.utc
        )
        days_left = (exp - datetime.now(timezone.utc)).days
    except ValueError:
        pass
    return {
        "host": host,
        "port": int(port),
        "common_name": subject.get("commonName", ""),
        "issuer": issuer.get("organizationName", "") or issuer.get("commonName", ""),
        "not_before": cert.get("notBefore", ""),
        "not_after": not_after,
        "days_left": days_left,
        "san": san,
        "verified": not cert.get("verify_error"),
        "verify_error": cert.get("verify_error", ""),
    }
