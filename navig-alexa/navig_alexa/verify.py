"""Amazon Alexa request verification — the real checks, not decoration.

A public HTTPS endpoint that acts on voice commands must refuse anything that was
not signed by Amazon. This module implements the documented Alexa custom-skill
request checks:

1. ``SignatureCertChainUrl`` is an ``https://s3.amazonaws.com/echo.api/…`` URL
   (no userinfo, no unexpected port, no fragment or query).
2. The certificate at that URL carries ``echo-api.amazon.com`` in its SAN list and
   is currently valid.
3. ``Signature`` is a base64 RSA-SHA256 (PKCS#1 v1.5) signature of the **raw
   request body** under that certificate's public key.
4. ``Timestamp`` is within 150 seconds of this host's clock (replay window).
5. When ``alexa.skill_id`` is configured, ``context.System.application.applicationId``
   is that exact skill — another skill cannot drive this NAVIG install.

Certificate fetching is injectable and cached per verifier, so tests never touch
the network and a running server does not re-fetch Amazon's certificate for every
utterance. A cached certificate that fails the signature is refreshed once before
the request is refused (certificates rotate).
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Callable, Mapping

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtensionOID

_log = logging.getLogger(__name__)

CERT_HOST = "s3.amazonaws.com"
CERT_PATH_PREFIX = "/echo.api/"
ECHO_SERVICE_SAN = "echo-api.amazon.com"
MAX_CLOCK_SKEW_SECONDS = 150.0
MAX_CERT_BYTES = 64 * 1024
CERT_FETCH_TIMEOUT = 5.0
CERT_CACHE_TTL = 60 * 60.0

CertFetcher = Callable[[str], bytes]


class VerificationError(Exception):
    """A request failed one of Amazon's verification checks."""

    def __init__(self, reason: str, hint: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.hint = hint


def _header_map(headers: Mapping[str, str]) -> dict[str, str]:
    """Case-insensitive header lookup over an HTTPMessage or a plain dict."""
    out: dict[str, str] = {}
    try:
        items = headers.items()
    except AttributeError:  # pragma: no cover - defensive
        return out
    for key, value in items:
        if isinstance(key, str) and isinstance(value, str):
            out.setdefault(key.lower(), value)
    return out


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_timestamp(raw: str) -> datetime:
    """Parse Alexa's ISO-8601 ``Timestamp`` header into an aware UTC datetime."""
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no timezone")
    return parsed.astimezone(timezone.utc)


def check_timestamp(raw: str | None, *, now: datetime | None = None) -> None:
    """Reject a missing timestamp or one outside the 150-second replay window."""
    if not raw:
        raise VerificationError(
            "missing Timestamp header",
            hint="the request did not come from Alexa; a proxy may be rewriting it",
        )
    try:
        sent = parse_timestamp(raw)
    except (ValueError, TypeError) as exc:
        raise VerificationError(
            "Timestamp header is not an ISO-8601 instant", hint=str(exc)
        ) from exc
    current = _utc(now or now_utc())
    skew = abs((current - sent).total_seconds())
    if skew > MAX_CLOCK_SKEW_SECONDS:
        raise VerificationError(
            f"request timestamp is {int(skew)}s outside the 150s window",
            hint="check this host's clock (NTP); Alexa and NAVIG must agree within 150s",
        )


def validate_cert_url(raw: str) -> str:
    """Return *raw* if it is a legitimate Alexa certificate-chain URL."""
    if not raw or not raw.strip():
        raise VerificationError("missing SignatureCertChainUrl header")
    url = raw.strip()
    if not url.lower().startswith("https://"):
        raise VerificationError("certificate URL is not HTTPS")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise VerificationError("certificate URL is not HTTPS")
    if parsed.username or parsed.password:
        raise VerificationError("certificate URL carries credentials")
    host = (parsed.hostname or "").lower()
    if host != CERT_HOST:
        raise VerificationError(
            "certificate URL is not hosted on Amazon", hint=f"expected host {CERT_HOST}"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise VerificationError("certificate URL has an invalid port") from exc
    if port not in (None, 443):
        raise VerificationError("certificate URL uses a non-standard port")
    if not parsed.path.startswith(CERT_PATH_PREFIX):
        raise VerificationError(
            "certificate URL is outside /echo.api/",
            hint=f"expected a path starting {CERT_PATH_PREFIX}",
        )
    if parsed.query or parsed.fragment:
        raise VerificationError("certificate URL has a query string or fragment")
    return url


def _dns_names(cert: x509.Certificate) -> list[str]:
    try:
        san = cert.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME)
    except x509.ExtensionNotFound:
        return []
    return [str(name) for name in san.value.get_values_for_type(x509.DNSName)]


def _validity(cert: x509.Certificate) -> tuple[datetime, datetime]:
    not_before = getattr(cert, "not_valid_before_utc", None)
    not_after = getattr(cert, "not_valid_after_utc", None)
    if not_before is None or not_after is None:  # pragma: no cover - cryptography < 42
        not_before = cert.not_valid_before.replace(tzinfo=timezone.utc)
        not_after = cert.not_valid_after.replace(tzinfo=timezone.utc)
    return _utc(not_before), _utc(not_after)


def load_certificate(pem: bytes | str, *, now: datetime | None = None) -> x509.Certificate:
    """Parse an Alexa certificate and enforce its identity and validity."""
    try:
        data = pem.encode("utf-8") if isinstance(pem, str) else pem
        cert = x509.load_pem_x509_certificate(data)
    except (ValueError, TypeError) as exc:
        raise VerificationError("signing certificate is not valid PEM", hint=str(exc)) from exc
    if ECHO_SERVICE_SAN not in _dns_names(cert):
        raise VerificationError(
            "certificate is not an Amazon Echo service certificate",
            hint=f"its SAN list does not contain {ECHO_SERVICE_SAN}",
        )
    current = _utc(now or now_utc())
    not_before, not_after = _validity(cert)
    if current < not_before or current > not_after:
        raise VerificationError(
            "signing certificate is not currently valid",
            hint="check this host's clock; the cached certificate is refreshed automatically",
        )
    return cert


def check_signature(cert: x509.Certificate, signature_header: str, body: bytes) -> None:
    """Verify the base64 RSA-SHA256 signature over the raw request body."""
    if not signature_header:
        raise VerificationError("missing Signature header")
    try:
        signature = base64.b64decode(signature_header.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise VerificationError("Signature header is not valid base64", hint=str(exc)) from exc
    public_key = cert.public_key()
    if not isinstance(public_key, rsa.RSAPublicKey):
        raise VerificationError("certificate public key is not RSA")
    try:
        public_key.verify(signature, body, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise VerificationError(
            "signature does not match the request body",
            hint="the body was altered in transit or the signature came from another key",
        ) from exc


def fetch_certificate(url: str, *, timeout: float = CERT_FETCH_TIMEOUT) -> bytes:
    """Fetch the signing certificate over HTTPS (trusted CA, bounded size, no redirect escape)."""
    validate_cert_url(url)
    request = urllib.request.Request(url, headers={"User-Agent": "navig-alexa/0.1"})
    try:
        with urllib.request.urlopen(
            request, timeout=timeout, context=ssl.create_default_context()
        ) as response:
            final_url = response.geturl()
            validate_cert_url(final_url)  # a redirect must still land on Amazon
            data = response.read(MAX_CERT_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise VerificationError(
            f"could not fetch the signing certificate (HTTP {exc.code})",
            hint="outbound HTTPS to s3.amazonaws.com is required",
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise VerificationError(
            "could not fetch the signing certificate",
            hint="outbound HTTPS to s3.amazonaws.com is required",
        ) from exc
    if len(data) > MAX_CERT_BYTES:
        raise VerificationError("signing certificate is unexpectedly large")
    return data


class RequestVerifier:
    """Verifies Alexa requests. One instance per server, so the certificate cache is shared."""

    def __init__(
        self,
        *,
        expected_skill_id: str = "",
        cert_fetcher: CertFetcher | None = None,
        clock: Callable[[], datetime] | None = None,
        cert_cache_ttl: float = CERT_CACHE_TTL,
    ) -> None:
        self.expected_skill_id = (expected_skill_id or "").strip()
        self._fetch: CertFetcher = cert_fetcher or fetch_certificate
        self._clock: Callable[[], datetime] = clock or now_utc
        self._cache_ttl = max(0.0, float(cert_cache_ttl))
        self._cache: dict[str, tuple[x509.Certificate, float]] = {}
        self._lock = threading.Lock()

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def verify(self, headers: Mapping[str, str], body: bytes | str) -> None:
        """Raise :class:`VerificationError` unless the request is genuine and ours."""
        raw_body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        header_map = _header_map(headers)
        now = _utc(self._clock())
        cert_url = validate_cert_url(header_map.get("signaturecertchainurl", ""))
        check_timestamp(header_map.get("timestamp"), now=now)
        cert, cached = self._certificate(cert_url, now)
        signature = header_map.get("signature", "")
        try:
            check_signature(cert, signature, raw_body)
        except VerificationError:
            if not cached:
                raise
            # A cached certificate may have rotated: fetch once more, then give up.
            cert, _ = self._certificate(cert_url, now, force_refresh=True)
            check_signature(cert, signature, raw_body)
        if self.expected_skill_id:
            self._check_skill_id(raw_body)

    def _certificate(
        self, url: str, now: datetime, *, force_refresh: bool = False
    ) -> tuple[x509.Certificate, bool]:
        with self._lock:
            entry = self._cache.get(url)
        if not force_refresh and entry is not None and entry[1] > time.monotonic():
            return entry[0], True
        pem = self._fetch(url)
        cert = load_certificate(pem, now=now)
        if self._cache_ttl > 0:
            with self._lock:
                self._cache[url] = (cert, time.monotonic() + self._cache_ttl)
        return cert, False

    def _check_skill_id(self, body: bytes) -> None:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VerificationError("request body is not valid JSON", hint=str(exc)) from exc
        if not isinstance(payload, dict):
            raise VerificationError("request body is not a JSON object")
        try:
            app_id = payload["context"]["System"]["application"]["applicationId"]
        except (KeyError, TypeError):
            raise VerificationError(
                "request carries no application id",
                hint="expected context.System.application.applicationId",
            ) from None
        if not isinstance(app_id, str) or app_id != self.expected_skill_id:
            raise VerificationError(
                "request is for a different Alexa skill",
                hint="alexa.skill_id is set; match it in the Developer Console",
            )


def verify_request(
    headers: Mapping[str, str],
    body: bytes | str,
    *,
    expected_skill_id: str = "",
    now: datetime | None = None,
    cert_fetcher: CertFetcher | None = None,
) -> None:
    """One-shot verification (convenience around :class:`RequestVerifier`)."""
    clock = (lambda: _utc(now)) if now is not None else None
    RequestVerifier(
        expected_skill_id=expected_skill_id,
        cert_fetcher=cert_fetcher,
        clock=clock,
    ).verify(headers, body)


def application_id_of(request: dict) -> str:
    """The ``applicationId`` inside an already-parsed Alexa request, or ``""``."""
    try:
        value = request["context"]["System"]["application"]["applicationId"]
    except (KeyError, TypeError):
        return ""
    return value if isinstance(value, str) else ""
