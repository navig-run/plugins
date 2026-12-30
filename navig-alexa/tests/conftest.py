"""Shared test helpers — signed Alexa requests and a fake home backend, no network.

Nothing here touches the network, spawns ``navig``, or binds a port: certificate
generation is local cryptography, and every subprocess call is scripted.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
from dataclasses import dataclass
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from navig_alexa.backend import Outcome
from navig_alexa.config import Settings
from navig_alexa.testkit import build_intent_request

CERT_URL = "https://s3.amazonaws.com/echo.api/echo-api-cert.pem"
ECHO_SAN = "echo-api.amazon.com"


@dataclass(frozen=True)
class CertBundle:
    """A generated key + certificate that impersonates the Echo service for tests."""

    key: rsa.RSAPrivateKey
    cert: x509.Certificate
    pem: bytes


def make_certificate(
    *,
    san: str = ECHO_SAN,
    key: rsa.RSAPrivateKey | None = None,
    not_before: dt.datetime | None = None,
    not_after: dt.datetime | None = None,
) -> CertBundle:
    private_key = key or rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.timezone.utc)
    start = not_before or (now - dt.timedelta(minutes=5))
    end = not_after or (now + dt.timedelta(days=30))
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ECHO_SAN)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(san)]), critical=False)
        .sign(private_key, hashes.SHA256())
    )
    return CertBundle(
        key=private_key,
        cert=cert,
        pem=cert.public_bytes(serialization.Encoding.PEM),
    )


@pytest.fixture(scope="session")
def cert_bundle() -> CertBundle:
    return make_certificate()


def sign_headers(
    bundle: CertBundle,
    body: bytes,
    *,
    timestamp: dt.datetime | None = None,
    cert_url: str = CERT_URL,
) -> dict[str, str]:
    """The three headers Alexa sends, signed over *body*."""
    moment = timestamp or dt.datetime.now(dt.timezone.utc)
    signature = bundle.key.sign(body, padding.PKCS1v15(), hashes.SHA256())
    return {
        "SignatureCertChainUrl": cert_url,
        "Signature": base64.b64encode(signature).decode("ascii"),
        "Timestamp": moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


APP_ID = "amzn1.ask.skill.test-skill"


def signed_body(
    application_id: str = APP_ID,
    *,
    intent: str = "DeviceOnIntent",
    slots: dict[str, str] | None = None,
) -> bytes:
    request = build_intent_request(
        intent,
        slots if slots is not None else {"device": "desk lamp"},
        application_id=application_id,
    )
    return json.dumps(request).encode("utf-8")


class FakeBackend:
    """Stands in for :class:`navig_alexa.backend.Backend`: records, never calls out."""

    def __init__(
        self,
        *,
        inventory: list[dict[str, Any]] | None = None,
        outcomes: dict[str, Outcome] | None = None,
        available: dict[str, bool] | None = None,
    ) -> None:
        self.settings = Settings()
        self.calls: list[tuple[Any, ...]] = []
        self.inventory_entries = list(inventory or [])
        self.outcomes = dict(outcomes or {})
        self.available_verbs = dict(available or {})

    def _record(self, name: str, *args: Any) -> Outcome:
        self.calls.append((name, *args))
        scripted = self.outcomes.get(name)
        if scripted is not None:
            return scripted
        detail = " ".join(str(arg) for arg in args if str(arg))
        speech = f"{name} {detail}".strip() + " ok"
        return Outcome(True, speech, detail=f"{name} detail")

    # Backend surface used by the handler and the CLI.
    def available(self, verb: str) -> bool:
        self.calls.append(("available", verb))
        return self.available_verbs.get(verb, False)

    def inventory(self) -> list[dict[str, Any]]:
        self.calls.append(("inventory",))
        return list(self.inventory_entries)

    def device(self, action: str, device: str) -> Outcome:
        return self._record("device", action, device)

    def set_value(self, device: str, assignment: str) -> Outcome:
        return self._record("set_value", device, assignment)

    def vacuum(self, action: str, device: str = "") -> Outcome:
        return self._record("vacuum", action, device)

    def status(self) -> Outcome:
        return self._record("status")

    def brief(self) -> Outcome:
        return self._record("brief")

    def ask(self, action: str) -> Outcome:
        return self._record("ask", action)

    def speak(self, text: str, room: str = "") -> Outcome:
        return self._record("speak", text, room)


class TestAids:
    """One object exposing every shared helper, so test modules import only the plugin."""

    app_id = APP_ID
    cert_url = CERT_URL

    def __init__(self, bundle: CertBundle) -> None:
        self.bundle = bundle

    def make_certificate(self, **kwargs: Any) -> CertBundle:
        return make_certificate(**kwargs)

    def headers(self, body: bytes, **kwargs: Any) -> dict[str, str]:
        return sign_headers(self.bundle, body, **kwargs)

    def headers_with(self, bundle: CertBundle, body: bytes, **kwargs: Any) -> dict[str, str]:
        return sign_headers(bundle, body, **kwargs)

    def body(self, application_id: str = APP_ID, **kwargs: Any) -> bytes:
        return signed_body(application_id, **kwargs)


@pytest.fixture(scope="session")
def aids(cert_bundle: CertBundle) -> TestAids:
    return TestAids(cert_bundle)


class MemoryVault:
    """The two calls this plugin makes to the navig vault; like it, it gives back "value"."""

    def __init__(self) -> None:
        self.kept: dict[str, str] = {}

    def get_secret(self, label: str) -> str:
        return self.kept[label]

    def put(self, label: str, payload: bytes, *, provider: str) -> None:
        self.kept[label] = json.loads(payload)["value"]


@pytest.fixture(autouse=True)
def vault(monkeypatch: pytest.MonkeyPatch) -> MemoryVault:
    """The operator's vault is never read or written by a test."""
    from navig_alexa import home  # noqa: PLC0415

    memory = MemoryVault()
    monkeypatch.setattr(home, "_vault", lambda: memory)
    return memory


@pytest.fixture
def fake_backend() -> type[FakeBackend]:
    """The FakeBackend class (instantiate per test with scripted outcomes)."""
    return FakeBackend

