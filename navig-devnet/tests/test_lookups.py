"""DevNet lookup engine — hermetic (no network). Patches the socket/ssl/whois
seams so the validation, fallback and parsing logic is exercised offline."""

from __future__ import annotations

import sys

import pytest

from navig_devnet import lookups
from navig_devnet.lookups import (
    LookupError,
    clean_domain,
    dns_lookup,
    ssl_inspect,
    whois_lookup,
)


# ── clean_domain ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("example.com", "example.com"),
        ("HTTPS://Example.com/some/path", "example.com"),
        ("sub.example.co.uk.", "sub.example.co.uk"),
        ("user@mail.example.com", "mail.example.com"),
    ],
)
def test_clean_domain_normalises(raw, expected):
    assert clean_domain(raw) == expected


@pytest.mark.parametrize("bad", ["", "   ", "a b", "a; rm -rf /", "..", "http://"])
def test_clean_domain_rejects(bad):
    with pytest.raises(LookupError):
        clean_domain(bad)


# ── dns_lookup ───────────────────────────────────────────────────────────────
def test_dns_rejects_unknown_type():
    with pytest.raises(LookupError):
        dns_lookup("example.com", record_type="BOGUS")


def test_dns_stdlib_fallback_for_a(monkeypatch):
    # Hide dnspython → force the stdlib A path; stub getaddrinfo.
    monkeypatch.setitem(sys.modules, "dns.resolver", None)
    monkeypatch.setattr(
        lookups.socket, "getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )
    out = dns_lookup("example.com", "A")
    assert out == {
        "domain": "example.com", "type": "A",
        "records": ["93.184.216.34"], "engine": "stdlib",
    }


def test_dns_stdlib_cannot_do_mx(monkeypatch):
    monkeypatch.setitem(sys.modules, "dns.resolver", None)
    with pytest.raises(LookupError, match="dnspython"):
        dns_lookup("example.com", "MX")


@pytest.mark.parametrize(
    ("ip", "expected"),
    [
        ("8.8.8.8", "8.8.8.8.in-addr.arpa."),
        ("2001:db8::1", "1.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.8.b.d.0.1.0.0.2.ip6.arpa."),
    ],
)
def test_dns_ptr_for_ip_queries_the_reverse_name(monkeypatch, ip, expected):
    dns_resolver = pytest.importorskip("dns.resolver")
    seen = {}

    class _Answer:
        rrset = None

    def fake_resolve(self, name, rtype, **kw):
        seen["name"], seen["rtype"] = str(name), rtype
        return _Answer()

    monkeypatch.setattr(dns_resolver.Resolver, "resolve", fake_resolve)
    out = dns_lookup(ip, "PTR")
    assert seen == {"name": expected, "rtype": "PTR"}
    assert out["domain"] == ip and out["records"] == []


# ── whois_lookup ─────────────────────────────────────────────────────────────
def test_whois_follows_referral(monkeypatch):
    calls = []

    def fake_query(server, domain, timeout=6.0):
        calls.append(server)
        if server == "whois.iana.org":
            return "refer: whois.verisign-grs.com\n% iana stub\n"
        return "Domain Name: EXAMPLE.COM\nRegistrar: Example Registrar\n"

    monkeypatch.setattr(lookups, "_whois_query", fake_query)
    out = whois_lookup("example.com")
    assert out["server"] == "whois.verisign-grs.com"
    assert "Example Registrar" in out["raw"]
    assert calls == ["whois.iana.org", "whois.verisign-grs.com"]


def test_whois_keeps_iana_answer_when_no_referral(monkeypatch):
    monkeypatch.setattr(
        lookups, "_whois_query",
        lambda server, domain, timeout=6.0: "no referral here\n",
    )
    out = whois_lookup("example.org")
    assert out["server"] == "whois.iana.org"


# ── ssl_inspect ──────────────────────────────────────────────────────────────
def test_ssl_inspect_parses_cert(monkeypatch):
    fake_cert = {
        "subject": [[("commonName", "example.com")]],
        "issuer": [[("organizationName", "Example CA")]],
        "notBefore": "Jan  1 00:00:00 2026 GMT",
        "notAfter": "Jan  1 00:00:00 2099 GMT",
        "subjectAltName": [("DNS", "example.com"), ("DNS", "www.example.com")],
    }
    monkeypatch.setattr(lookups, "_fetch_peer_cert", lambda host, port: fake_cert)
    monkeypatch.setattr(lookups, "check_url", lambda url, policy=None: None)  # no real DNS
    out = ssl_inspect("example.com")
    assert out["common_name"] == "example.com"
    assert out["issuer"] == "Example CA"
    assert out["san"] == ["example.com", "www.example.com"]
    assert out["days_left"] > 0  # 2099 is comfortably in the future


def test_ssl_inspect_rejects_bad_port(monkeypatch):
    monkeypatch.setattr(lookups, "_fetch_peer_cert", lambda host, port: {})
    with pytest.raises(LookupError):
        ssl_inspect("example.com", port=99999)


@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "10.0.0.5"])
def test_ssl_inspect_blocks_internal_targets_before_connect(monkeypatch, host):
    from navig_sdk.ssrf import SsrfBlockedError

    def no_connect(host, port):
        raise AssertionError("connected to a blocked target")

    monkeypatch.setattr(lookups, "_fetch_peer_cert", no_connect)
    monkeypatch.setattr(lookups, "policy_from_config", lambda: lookups.SsrfPolicy())
    with pytest.raises(SsrfBlockedError):
        ssl_inspect(host, port=22)


def test_ssl_inspect_allow_private_opt_in(monkeypatch):
    monkeypatch.setattr(lookups, "_fetch_peer_cert", lambda host, port: {})
    out = ssl_inspect("127.0.0.1", allow_private=True)
    assert out["host"] == "127.0.0.1"


def test_ssl_inspect_reports_an_expired_self_signed_cert(tmp_path):
    """A cert that fails verification is still read and reported, not a handshake error."""
    pytest.importorskip("cryptography")
    import datetime as dt
    import socket
    import ssl as _ssl
    import threading

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=30))
        .not_valid_after(now - dt.timedelta(days=3))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
        .sign(key, hashes.SHA256())
    )
    cert_pem = tmp_path / "cert.pem"
    key_pem = tmp_path / "key.pem"
    cert_pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_pem.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    sctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_SERVER)
    sctx.load_cert_chain(str(cert_pem), str(key_pem))
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    def serve():
        for _ in range(2):  # the verified attempt, then the unverified read
            try:
                conn, _addr = srv.accept()
            except OSError:
                return
            try:
                with sctx.wrap_socket(conn, server_side=True) as tls:
                    tls.recv(1)
            except (OSError, _ssl.SSLError):
                pass

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        out = ssl_inspect("127.0.0.1", port=port, allow_private=True)
    finally:
        srv.close()
        t.join(5)
    assert out["common_name"] == "localhost"
    assert out["san"] == ["localhost"]
    assert out["days_left"] is not None and out["days_left"] < 0
    assert out["verified"] is False
    assert out["verify_error"]
