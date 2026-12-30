"""Transports for the collectors — stdlib only.

Four seams:

* :func:`http_request` / :func:`http_json` — HTTPS with a stable UA, HTTP errors
  returned as data (a 404 is evidence, not an exception).
* :func:`doh_query` — DNS over HTTPS (Cloudflare JSON API). Works on every
  platform without dnspython and gives CAA/DS/TXT uniformly.
* :func:`udp_dns` — a minimal DNS client used *only* to probe filter resolvers
  (DNSFilter), where the question is "what does this resolver answer", not "what
  does the zone say".
* :func:`whois` — port 43, raw text, no parsing opinion.

Everything raises :class:`NetError` on transport failure so a collector can
degrade to ``{"ok": False, "error": ...}`` without taking the audit down.
"""

from __future__ import annotations

import json
import socket
import ssl
import struct
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "navig-domain-audit/0.1 (+https://navig.run)"
DEFAULT_TIMEOUT = 12.0
DOH_URL = "https://cloudflare-dns.com/dns-query"

RECORD_TYPES = {
    "A": 1,
    "NS": 2,
    "CNAME": 5,
    "SOA": 6,
    "MX": 15,
    "TXT": 16,
    "AAAA": 28,
    "DS": 43,
    "DNSKEY": 48,
    "CAA": 257,
}
RCODES = {
    0: "NOERROR",
    1: "FORMERR",
    2: "SERVFAIL",
    3: "NXDOMAIN",
    4: "NOTIMP",
    5: "REFUSED",
}


class NetError(RuntimeError):
    """Transport failure inside a collector."""


# ── HTTP ──────────────────────────────────────────────────────────────────────


def http_request(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    headers: dict[str, str] | None = None,
    method: str = "GET",
) -> dict:
    """GET/HEAD ``url``; HTTP error statuses are returned, not raised."""
    req = urllib.request.Request(url, method=method)
    req.add_header("User-Agent", USER_AGENT)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = resp.read()
            return {
                "status": resp.status,
                "headers": {k.lower(): v for k, v in resp.headers.items()},
                "body": body,
                "url": resp.geturl(),
            }
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp else b""
        return {
            "status": exc.code,
            "headers": {k.lower(): v for k, v in (exc.headers or {}).items()},
            "body": body,
            "url": url,
        }
    except Exception as exc:  # noqa: BLE001 — every transport failure is the same fact
        raise NetError(f"{url}: {exc}") from exc


def http_json(url: str, **kwargs) -> dict:
    res = http_request(url, **kwargs)
    text = res["body"].decode("utf-8", "replace")
    try:
        res["json"] = json.loads(text)
    except json.JSONDecodeError as exc:
        raise NetError(f"{url}: response is not JSON ({text[:120]!r})") from exc
    return res


# ── DNS over HTTPS ────────────────────────────────────────────────────────────


def doh_query(
    name: str,
    rtype: str = "A",
    *,
    timeout: float = 8.0,
    resolver: str = DOH_URL,
) -> dict:
    """One DNS question over DoH; empty ``data`` means NODATA, status says why."""
    rtype_upper = rtype.upper()
    if rtype_upper not in RECORD_TYPES:
        raise NetError(f"unsupported record type: {rtype}")
    url = (
        f"{resolver}?name={urllib.parse.quote(name)}"
        f"&type={RECORD_TYPES[rtype_upper]}&do=1"
    )
    payload = http_json(url, timeout=timeout, headers={"Accept": "application/dns-json"})
    data = payload["json"]
    answers = data.get("Answer") or []
    status = data.get("Status")
    return {
        "name": name,
        "type": rtype_upper,
        "status": RCODES.get(status, str(status)),
        "ad": bool(data.get("AD")),
        "ttl": answers[0].get("TTL") if answers else None,
        "data": [str(a.get("data", "")).strip() for a in answers],
        "raw": data,
    }


def doh_records(name: str, rtype: str, **kwargs) -> list[str]:
    return doh_query(name, rtype, **kwargs)["data"]


# ── raw DNS over UDP (filter-resolver probing) ────────────────────────────────


def _encode_name(name: str) -> bytes:
    out = b""
    for label in name.rstrip(".").split("."):
        raw = label.encode("idna")
        out += bytes([len(raw)]) + raw
    return out + b"\x00"


def _read_name(packet: bytes, offset: int) -> tuple[str, int]:
    parts: list[str] = []
    end = offset
    jumped = False
    while True:
        length = packet[offset]
        if length == 0:
            offset += 1
            if not jumped:
                end = offset
            break
        if length & 0xC0 == 0xC0:
            pointer = struct.unpack("!H", packet[offset : offset + 2])[0] & 0x3FFF
            if not jumped:
                end = offset + 2
            jumped = True
            offset = pointer
            continue
        parts.append(packet[offset + 1 : offset + 1 + length].decode("latin-1"))
        offset += 1 + length
        if not jumped:
            end = offset
    return ".".join(parts), end


def udp_dns(
    server: str,
    name: str,
    rtype: str = "A",
    *,
    timeout: float = 4.0,
    port: int = 53,
) -> dict:
    """Ask one resolver directly over UDP. Returns its answer, not the truth."""
    qtype = RECORD_TYPES.get(rtype.upper(), 1)
    tid = 0x4E41
    packet = (
        struct.pack("!HHHHHH", tid, 0x0100, 1, 0, 0, 0)
        + _encode_name(name)
        + struct.pack("!HH", qtype, 1)
    )
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(packet, (server, port))
            data, _ = sock.recvfrom(4096)
    except OSError as exc:
        raise NetError(f"udp {server}: {exc}") from exc

    _tid, flags, _qd, ancount, _ns, _ar = struct.unpack("!HHHHHH", data[:12])
    rcode = flags & 0x000F
    offset = 12
    _qname, offset = _read_name(data, offset)
    offset += 4
    answers: list[str] = []
    for _ in range(ancount):
        _aname, offset = _read_name(data, offset)
        atype, _aclass, _attl, rdlength = struct.unpack("!HHIH", data[offset : offset + 10])
        offset += 10
        rdata = data[offset : offset + rdlength]
        offset += rdlength
        if atype == 1 and rdlength == 4:
            answers.append(socket.inet_ntoa(rdata))
    return {"status": RCODES.get(rcode, str(rcode)), "rcode": rcode, "answers": answers}


# ── WHOIS ─────────────────────────────────────────────────────────────────────


def whois(server: str, query: str, *, timeout: float = 8.0, port: int = 43) -> str:
    """Raw port-43 WHOIS text. The caller decides what the fields mean."""
    try:
        with socket.create_connection((server, port), timeout=timeout) as sock:
            sock.sendall((query + "\r\n").encode())
            chunks: list[bytes] = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
    except OSError as exc:
        raise NetError(f"whois {server}: {exc}") from exc
    return b"".join(chunks).decode("utf-8", "replace")
