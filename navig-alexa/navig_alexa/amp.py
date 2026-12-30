"""Alexa Media Player integration (optional): login, device inventory, announce, routines.

This is the **unofficial** half of the plugin, built on `alexapy` — the library behind
Home Assistant's Alexa Media Player. It logs in as the owner's Amazon account and talks
to the same endpoints the Alexa app uses. Amazon has no public API for this: it can break
or be cut off at any time, and it carries the usual account/ToS risk. That is documented
in the README and warned about by ``navig alexa setup``.

Design rules this module holds to:

* **Lazy import.** ``alexapy`` is an optional extra; nothing imports it at module load,
  so the Official Custom Skill half of the plugin keeps working without it and the CLI
  prints an exact install hint instead of a traceback.
* **No secrets in output.** Passwords, OTPs, cookies and tokens are never printed, logged
  or written to the state file. ``state.json`` holds the account email, the Amazon domain
  and the timestamps/counts — nothing that is a credential.
* **Per-device honesty.** Announcements are sent one speaker at a time so each result can
  be reported: a failed Echo is a failed row, never a silently dropped one.
* **No invented API.** Routines come from ``AlexaAPI.get_automations`` and run through
  ``AlexaAPI.run_routine``; the documented limitation (only utterance-triggered routines
  can be started) is raised as an error, not worked around with a fake success.

The adapter targets the alexapy API as shipped from 1.33 through 1.42: ``AlexaLogin``
with an ``outputpath`` callback, static ``AlexaAPI.get_devices`` / ``get_automations``,
and instance ``send_announcement`` / ``send_tts`` / ``run_routine``.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from navig_alexa.config import Settings

_log = logging.getLogger(__name__)

INSTALL_HINT = 'pip install "navig-alexa[alexa]"   (or: pip install "alexapy>=1.33")'
DEFAULT_DOMAIN = "amazon.com"
AMAZON_DOMAIN_RE = re.compile(r"^amazon\.[a-z]{2,20}(?:\.[a-z]{2,20})?$")
ANNOUNCE_MAX_CHARS = 500
ASK_TIMEOUT = 300.0

#: Announcement locale per Amazon marketplace (Alexa speaks the Echo's own language).
LOCALE_BY_DOMAIN: dict[str, str] = {
    "amazon.com": "en-US",
    "amazon.ca": "en-CA",
    "amazon.co.uk": "en-GB",
    "amazon.com.au": "en-AU",
    "amazon.in": "en-IN",
    "amazon.fr": "fr-FR",
    "amazon.de": "de-DE",
    "amazon.it": "it-IT",
    "amazon.es": "es-ES",
    "amazon.com.mx": "es-MX",
    "amazon.com.br": "pt-BR",
    "amazon.co.jp": "ja-JP",
    "amazon.nl": "nl-NL",
    "amazon.se": "sv-SE",
    "amazon.pl": "pl-PL",
    "amazon.com.tr": "tr-TR",
    "amazon.ae": "en-AE",
    "amazon.sa": "ar-SA",
    "amazon.sg": "en-SG",
}


def locale_for_domain(domain: str) -> str:
    """The BCP-47 locale matching an Amazon marketplace (default ``en-US``)."""
    return LOCALE_BY_DOMAIN.get((domain or "").strip().lower(), "en-US")

AskFn = Callable[..., str]
NoteFn = Callable[[str], None]


# ── errors ─────────────────────────────────────────────────────────────────────


class AmpError(Exception):
    """An Alexa Media Player action failed; the message is safe to show the operator."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


class AmpUnavailable(AmpError):
    """alexapy is not installed."""


class AmpLoginRequired(AmpError):
    """No stored session, or the stored session is no longer valid."""


class AmpLoginFailed(AmpError):
    """Amazon refused the login (bad password, blocked 2FA, captcha…)."""


class AmpUnsupported(AmpError):
    """The installed alexapy version does not expose what this command needs."""


# ── dataclasses ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class StoredSession:
    """What is on disk: an account email, the Amazon domain and the state snapshot."""

    email: str
    domain: str
    state: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LoginResult:
    """The result of an interactive login."""

    email: str
    domain: str
    alexapy_version: str
    echo_count: int = 0
    smart_home_count: int = 0
    inventory_error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "email": masked_email(self.email),
            "domain": self.domain,
            "alexapy_version": self.alexapy_version,
            "echo_count": self.echo_count,
            "smart_home_count": self.smart_home_count,
            "inventory_error": self.inventory_error,
        }


@dataclass(frozen=True)
class DeviceRow:
    """One Echo device or one Alexa smart-home appliance."""

    name: str
    kind: str  # "echo" | "appliance"
    device_type: str = ""
    family: str = ""
    online: bool | None = None
    identifier: str = ""
    capabilities: tuple[str, ...] = ()
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "device_type": self.device_type,
            "family": self.family,
            "online": self.online,
            "id": self.identifier,
            "capabilities": list(self.capabilities),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DeviceInventory:
    """Everything the Alexa account exposes to alexapy."""

    echos: list[DeviceRow] = field(default_factory=list)
    appliances: list[DeviceRow] = field(default_factory=list)
    smart_home_error: str = ""

    @property
    def total(self) -> int:
        return len(self.echos) + len(self.appliances)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "echo_count": len(self.echos),
            "smart_home_count": len(self.appliances),
            "total": self.total,
            "echos": [row.as_dict() for row in self.echos],
            "appliances": [row.as_dict() for row in self.appliances],
            "smart_home_error": self.smart_home_error,
        }


@dataclass(frozen=True)
class AnnounceRow:
    device: str
    ok: bool
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"device": self.device, "ok": self.ok, "error": self.error}


@dataclass(frozen=True)
class AnnounceResult:
    message: str
    method: str
    rows: list[AnnounceRow]

    @property
    def ok(self) -> bool:
        return bool(self.rows) and all(row.ok for row in self.rows)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "method": self.method,
            "message": self.message,
            "devices": [row.as_dict() for row in self.rows],
        }


@dataclass(frozen=True)
class RoutineRow:
    name: str
    utterance: str = ""
    trigger: str = ""
    routine_id: str = ""
    enabled: bool | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "utterance": self.utterance,
            "trigger": self.trigger,
            "id": self.routine_id,
            "enabled": self.enabled,
        }


@dataclass(frozen=True)
class RoutineRun:
    name: str
    utterance: str

    def as_dict(self) -> dict[str, Any]:
        return {"ok": True, "routine": self.name, "utterance": self.utterance}


# ── optional import / small helpers ────────────────────────────────────────────


def load_alexapy() -> Any:
    """Import alexapy lazily, or raise with the exact install command."""
    try:
        return importlib.import_module("alexapy")
    except ImportError as exc:
        raise AmpUnavailable(
            "Alexa Media Player needs the optional alexapy package.",
            INSTALL_HINT,
        ) from exc


def alexapy_version() -> str | None:
    """The installed alexapy version without importing it (``None`` when absent)."""
    from importlib.metadata import PackageNotFoundError, version  # noqa: PLC0415

    try:
        return version("alexapy")
    except PackageNotFoundError:
        return None


async def _maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value) or asyncio.isfuture(value):
        return await value
    return value


def _one_line(text: Any, limit: int = 180) -> str:
    return " ".join(str(text).split())[:limit].strip()


_EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.\w+")
_SECRET_PAIR_RE = re.compile(
    r"(?i)\b(password|otp|token|cookie|csrf|session[_-]?id|securitycode)\b\s*[=:]\s*[^\s,;]+"
)


def sanitize_error(value: Any, limit: int = 180) -> str:
    """A one-line failure reason with email addresses and secret=value pairs masked."""
    text = _one_line(value, limit)
    text = _EMAIL_RE.sub("<email>", text)
    return _SECRET_PAIR_RE.sub(r"\1=<redacted>", text)


def masked_email(email: str) -> str:
    """``alice@example.com`` → ``a***@example.com`` (recognisable, not readable)."""
    text = (email or "").strip()
    local, _, domain = text.partition("@")
    if not domain:
        return text[:2] + "***" if text else ""
    return f"{local[:1]}***@{domain}"


def validate_domain(domain: str) -> str:
    """Accept only an Amazon marketplace domain (``amazon.com``, ``amazon.fr`` …)."""
    value = (domain or "").strip().lower()
    if not value:
        return DEFAULT_DOMAIN
    if not AMAZON_DOMAIN_RE.match(value):
        raise AmpError(
            f"{domain!r} is not an Amazon marketplace domain",
            "use --domain amazon.com (or amazon.fr, amazon.co.uk, amazon.de …)",
        )
    return value


# ── where the session lives ────────────────────────────────────────────────────


def session_dir() -> Path:
    """``~/.navig/alexa`` (honours ``NAVIG_CONFIG_DIR`` through the plugin SDK)."""
    try:
        from navig_sdk.host import config_dir  # noqa: PLC0415
    except ImportError:  # pragma: no cover - navig-sdk is a declared dependency
        return Path.home() / ".navig" / "alexa"
    return config_dir() / "alexa"


def state_path() -> Path:
    return session_dir() / "state.json"


def _cookie_files() -> list[Path]:
    root = session_dir()
    if not root.exists():
        return []
    allowed = {".cookies", ".pickle", ".txt"}
    return [path for path in root.rglob("*") if path.is_file() and path.suffix in allowed]


def _parse_cookie_email(path: Path) -> str:
    """``alexa_media.alice@example.com.cookies`` → ``alice@example.com``."""
    name = path.name
    marker = "alexa_media."
    if marker in name:
        name = name.split(marker, 1)[1]
    for suffix in (".cookies", ".pickle", ".txt"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name.replace(".cookies", "").strip()


def load_state() -> dict[str, Any]:
    """Read ``state.json``; a missing or unreadable file reads as ``{}``."""
    path = state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: dict[str, Any]) -> None:
    """Write the non-secret state snapshot with owner-only permissions."""
    path = state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
        try:
            from navig_sdk.host import atomic_write_text  # noqa: PLC0415
        except ImportError:  # pragma: no cover
            path.write_text(payload, encoding="utf-8")
        else:
            atomic_write_text(path, payload)
    except OSError as exc:  # pragma: no cover - a read-only config dir is unusual
        _log.debug("could not save the Alexa Media Player state: %s", type(exc).__name__)
        return
    _chmod_file(path)


def stored_emails() -> list[str]:
    """Account emails recoverable from the state file and from stored cookie names."""
    found: list[str] = []
    email = str(load_state().get("email") or "").strip()
    if email:
        found.append(email)
    for path in _cookie_files():
        candidate = _parse_cookie_email(path)
        if candidate and candidate not in found:
            found.append(candidate)
    return found


def stored_session() -> StoredSession | None:
    """The stored session (email + domain + state), or ``None`` when nothing is stored."""
    state = load_state()
    emails = stored_emails()
    if not emails:
        return None
    email = str(state.get("email") or emails[0])
    domain = validate_domain(str(state.get("amazon_domain") or DEFAULT_DOMAIN))
    return StoredSession(email=email, domain=domain, state=state)


def _chmod_file(path: Path) -> None:
    try:
        from navig_sdk.host import set_owner_only_file_permissions  # noqa: PLC0415
    except ImportError:  # pragma: no cover
        set_owner_only_file_permissions = None  # type: ignore[assignment]
    try:
        if set_owner_only_file_permissions is not None:
            set_owner_only_file_permissions(path)
        elif os.name != "nt":
            os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - best effort, never a credential leak
        pass


def secure_session_dir(root: Path | None = None) -> None:
    """Make the session directory owner-only and every written file 0600."""
    directory = root or session_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(directory, 0o700)
    except OSError:  # pragma: no cover
        pass
    for path in directory.rglob("*"):
        if path.is_file():
            _chmod_file(path)


def _outputpath(relative: str) -> str:
    """The callback alexapy uses for every file it writes under our session dir."""
    target = session_dir() / relative
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError:  # pragma: no cover
        pass
    return str(target)


def session_status() -> dict[str, Any]:
    """Offline view of the Alexa Media Player session (no network, no secrets)."""
    state = load_state()
    emails = stored_emails()
    files = _cookie_files()
    version = alexapy_version()
    return {
        "alexapy_installed": version is not None,
        "alexapy_version": version,
        "logged_in": bool(emails),
        "emails": [masked_email(email) for email in emails],
        "session_files": len(files),
        "domain": state.get("amazon_domain") or (DEFAULT_DOMAIN if emails else None),
        "last_login_at": state.get("last_login_at"),
        "last_verified_at": state.get("last_verified_at"),
        "device_count": state.get("device_count"),
        "echo_count": state.get("echo_count"),
        "smart_home_count": state.get("smart_home_count"),
        "session_dir": str(session_dir()),
        "note": (
            "Session stored on disk (unverified until the next live command)."
            if emails
            else "Nobody is logged in."
        ),
    }


# ── normalisation (pure functions, no alexapy) ────────────────────────────────


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    return []


def _echo_devices(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        raw = raw.get("devices")
    return [item for item in _as_list(raw) if isinstance(item, dict)]


def normalize_echo_devices(raw: Any) -> list[DeviceRow]:
    """Echo/Show/Fire-TV rows from ``AlexaAPI.get_devices`` output."""
    rows: list[DeviceRow] = []
    for item in _echo_devices(raw):
        serial = str(item.get("serialNumber") or item.get("deviceSerialNumber") or "").strip()
        name = str(
            item.get("accountName")
            or item.get("deviceName")
            or item.get("name")
            or serial
            or "Echo"
        ).strip()
        family = str(item.get("deviceFamily") or "").strip()
        capabilities = item.get("capabilities")
        caps: list[str] = []
        if isinstance(capabilities, list):
            for capability in capabilities:
                if isinstance(capability, str):
                    caps.append(capability)
                elif isinstance(capability, dict):
                    label = capability.get("name") or capability.get("interfaceName")
                    if isinstance(label, str) and label:
                        caps.append(label)
        online = item.get("online")
        rows.append(
            DeviceRow(
                name=name,
                kind="echo",
                device_type=str(item.get("deviceType") or ""),
                family=family,
                online=bool(online) if isinstance(online, bool) else None,
                identifier=serial,
                capabilities=tuple(sorted(set(caps))),
                detail=str(item.get("deviceStatus") or item.get("softwareVersion") or ""),
            )
        )
    return rows


def _appliance_candidate(node: dict[str, Any]) -> bool:
    if not isinstance(node.get("friendlyName"), str) or not node.get("friendlyName", "").strip():
        return False
    if "deviceSerialNumber" in node:  # an Echo, already listed from get_devices
        return False
    markers = ("applianceId", "entityId", "applianceTypes", "applianceType", "manufacturerName")
    return any(marker in node for marker in markers)


def _appliance_type(node: dict[str, Any]) -> str:
    types = node.get("applianceTypes")
    if isinstance(types, list):
        for entry in types:
            if isinstance(entry, str) and entry:
                return entry
            if isinstance(entry, dict):
                value = entry.get("type") or entry.get("value")
                if isinstance(value, str) and value:
                    return value
    for key in ("applianceType", "type", "category"):
        value = node.get(key)
        if isinstance(value, str) and value:
            return value
    return "appliance"


def _walk_appliances(raw: Any) -> Iterable[dict[str, Any]]:
    seen: set[int] = set()
    stack: list[Any] = [raw]
    visited = 0
    while stack and visited < 5000:
        node = stack.pop()
        visited += 1
        if isinstance(node, dict):
            marker = id(node)
            if marker in seen:
                continue
            seen.add(marker)
            if _appliance_candidate(node):
                yield node
                continue
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return


def normalize_smart_home(raw: Any) -> list[DeviceRow]:
    """Smart-home appliance rows from alexapy's network/GraphQL payloads.

    The payload shape differs between alexapy versions (a JSON string decoded into a
    nested dict in 1.28, a list of ``legacyAppliance`` dicts in 1.30+); both are walked
    structurally for appliance-shaped dicts instead of assuming one schema.
    """
    rows: list[DeviceRow] = []
    seen_ids: set[str] = set()
    for node in _walk_appliances(raw):
        name = str(node.get("friendlyName") or "").strip()
        identifier = str(
            node.get("entityId") or node.get("applianceId") or node.get("id") or ""
        ).strip()
        key = identifier or name.lower()
        if key in seen_ids:
            continue
        seen_ids.add(key)
        enabled = node.get("isEnabled")
        if not isinstance(enabled, bool):
            enabled = node.get("enabled") if isinstance(node.get("enabled"), bool) else None
        manufacturer = str(
            node.get("manufacturerName") or node.get("manufacturer") or ""
        ).strip()
        model = str(node.get("modelName") or node.get("model") or "").strip()
        detail = " ".join(part for part in (manufacturer, model) if part)
        capabilities: list[str] = []
        for key_name in ("capabilities", "actions", "interfaces"):
            value = node.get(key_name)
            if isinstance(value, list):
                for entry in value:
                    if isinstance(entry, str):
                        capabilities.append(entry)
                    elif isinstance(entry, dict):
                        label = entry.get("name") or entry.get("interfaceName") or entry.get("type")
                        if isinstance(label, str) and label:
                            capabilities.append(label)
        rows.append(
            DeviceRow(
                name=name,
                kind="appliance",
                device_type=_appliance_type(node),
                family="APPLIANCE",
                online=enabled,
                identifier=identifier,
                capabilities=tuple(sorted(set(capabilities))),
                detail=detail,
            )
        )
    rows.sort(key=lambda row: (row.name.lower(), row.identifier))
    return rows


def _automations_list(raw: Any) -> list[dict[str, Any]] | None:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        for key in ("automations", "items", "data"):
            value = raw.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return None


def normalize_routines(raw: Any) -> list[RoutineRow]:
    """Routine rows from ``AlexaAPI.get_automations`` (list, or a wrapped payload)."""
    items = _automations_list(raw)
    if items is None:
        raise AmpUnsupported(
            "This alexapy version returned an unrecognised automation payload.",
            "update with: pip install -U alexapy",
        )
    rows: list[RoutineRow] = []
    for item in items:
        triggers = item.get("triggers")
        trigger = ""
        utterance = ""
        if isinstance(triggers, list) and triggers and isinstance(triggers[0], dict):
            first = triggers[0]
            trigger = str(first.get("type") or "").strip()
            payload = first.get("payload")
            if isinstance(payload, dict) and isinstance(payload.get("utterance"), str):
                utterance = payload["utterance"].strip()
        enabled = item.get("enabled")
        if not isinstance(enabled, bool):
            status = item.get("status")
            enabled = True if status == "ENABLED" else (False if status == "DISABLED" else None)
        rows.append(
            RoutineRow(
                name=str(item.get("name") or utterance or "unnamed routine").strip(),
                utterance=utterance,
                trigger=trigger,
                routine_id=str(item.get("automationId") or item.get("id") or ""),
                enabled=enabled,
            )
        )
    rows.sort(key=lambda row: row.name.lower())
    return rows


# ── the live client ────────────────────────────────────────────────────────────


class _TargetDevice:
    """The tiny device object ``AlexaAPI(device, login)`` expects (AMP's AlexaClient shape)."""

    def __init__(self, row: DeviceRow, locale: str = "en-US") -> None:
        self.device_serial_number = row.identifier
        self._device_type = row.device_type or "A3S5BH2HU6VAY"
        self._device_family = row.family or "ECHO"
        self._cluster_members: list[str] = []
        self._locale = locale


def _create_login(alexapy: Any, *, email: str, password: str, domain: str, otp_secret: str = "") -> Any:
    """Construct an ``AlexaLogin`` for our session directory (cookies persisted by alexapy).

    The 2FA keyword moved between alexapy releases (``otp`` → ``otp_secret``); it is
    mapped from the class signature instead of assuming one name. Any other unsupported
    keyword is dropped once, then an incompatible signature is reported honestly.
    """
    kwargs: dict[str, Any] = {
        "url": domain,
        "email": email,
        "password": password,
        "outputpath": _outputpath,
    }
    if otp_secret:
        import inspect  # noqa: PLC0415

        parameters: dict[str, Any] = {}
        try:
            parameters = dict(inspect.signature(alexapy.AlexaLogin).parameters)
        except (TypeError, ValueError):  # pragma: no cover - exotic callables
            parameters = {}
        has_var_kwargs = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        )
        if "otp_secret" in parameters or has_var_kwargs:
            kwargs["otp_secret"] = otp_secret
        elif "otp" in parameters:
            kwargs["otp"] = otp_secret
        else:
            kwargs["otp_secret"] = otp_secret  # let the TypeError fallback decide
    try:
        return alexapy.AlexaLogin(**kwargs)
    except TypeError:
        for key in list(kwargs):
            if key not in ("url", "email", "password", "outputpath"):
                kwargs.pop(key, None)
        try:
            return alexapy.AlexaLogin(**kwargs)
        except TypeError as exc:  # pragma: no cover - future API break
            raise AmpUnsupported(
                "The installed alexapy version has an incompatible AlexaLogin signature.",
                "update with: pip install -U alexapy",
            ) from exc


async def login_interactive(
    *,
    email: str,
    password: str,
    domain: str = DEFAULT_DOMAIN,
    ask: AskFn,
    note: NoteFn,
    otp_secret: str = "",
    max_rounds: int = 8,
) -> LoginResult:
    """Log in to Amazon, completing 2FA/captcha prompts in the terminal.

    *ask(message, secret=…) -> str* is the terminal prompt (injected so tests never
    block); *note(message)* narrates a step (a captcha URL, a claim-picker list).
    """
    alexapy = load_alexapy()
    domain = validate_domain(domain)
    email = (email or "").strip()
    if not email:
        raise AmpLoginFailed("an Amazon account email is required", "pass --email or answer the prompt")
    if not password:
        raise AmpLoginFailed("an Amazon password is required", "the password is never stored")
    secure_session_dir()
    login = _create_login(
        alexapy, email=email, password=password, domain=domain, otp_secret=otp_secret
    )
    data: dict[str, str] = {}
    status: dict[str, Any] = {}
    try:
        for _round in range(max_rounds):
            await _maybe_await(login.login(data=data or None))
            status = dict(getattr(login, "status", None) or {})
            if status.get("login_successful"):
                break
            if status.get("captcha_required"):
                image = status.get("captcha_image_url")
                if isinstance(image, str) and image.startswith("/"):
                    image = f"https://www.{domain}{image}"
                if image:
                    note(f"Amazon wants a CAPTCHA. Open this in a browser to read it: {image}")
                else:
                    note("Amazon wants a CAPTCHA; solve it in the Alexa/Amazon sign-in page.")
                data = {"captcha": ask("CAPTCHA code: ")}
                continue
            if status.get("securitycode_required"):
                data = {"securitycode": ask("Two-factor code (authenticator or SMS): ", secret=True)}
                continue
            if status.get("claimspicker_required"):
                note(str(status.get("claimspicker_message") or "Choose a verification method."))
                data = {"claimsoption": ask("Option number: ")}
                continue
            if status.get("authselect_required"):
                note(str(status.get("authselect_message") or "Choose where to send the OTP."))
                data = {"authselectoption": ask("Option number: ")}
                continue
            if status.get("verificationcode_required"):
                data = {"verificationcode": ask("Verification code: ", secret=True)}
                continue
            if (
                status.get("login_failed")
                or status.get("error_message")
                or status.get("ap_error")
                or status.get("action_required")
            ):
                raise AmpLoginFailed(
                    "Amazon refused the login. "
                    + sanitize_error(
                        status.get("error_message")
                        or status.get("message")
                        or "check the email and password, then retry",
                        160,
                    ),
                    "if Amazon asked for a captcha/2FA, retry and complete it; "
                    "see README → Alexa Media Player for the account-risk notes",
                )
            raise AmpLoginFailed(
                "the Amazon login did not reach a state this CLI understands",
                "retry; if it keeps happening, update alexapy (pip install -U alexapy)",
            )
        else:
            raise AmpLoginFailed(
                f"the login did not complete after {max_rounds} steps",
                "retry later; Amazon may be rate-limiting sign-in attempts",
            )
        if not status.get("login_successful"):
            raise AmpLoginFailed(
                "the Amazon login did not complete",
                "retry with navig alexa login",
            )
        secure_session_dir()
        inventory: DeviceInventory | None = None
        inventory_error = ""
        try:
            inventory = await fetch_inventory(login, persist=False)
        except AmpError as exc:
            inventory_error = exc.args[0] if exc.args else str(exc)
        except Exception as exc:  # noqa: BLE001 - the login itself succeeded
            inventory_error = sanitize_error(type(exc).__name__)
        now = _now()
        state = load_state()
        state.update(
            {
                "email": email,
                "amazon_domain": domain,
                "last_login_at": now,
                "alexapy_version": str(getattr(alexapy, "__version__", "") or alexapy_version() or ""),
            }
        )
        if inventory is not None:
            _record_inventory(state, inventory, now)
            state["last_verified_at"] = now
        save_state(state)
        return LoginResult(
            email=email,
            domain=domain,
            alexapy_version=str(state.get("alexapy_version") or ""),
            echo_count=len(inventory.echos) if inventory else 0,
            smart_home_count=len(inventory.appliances) if inventory else 0,
            inventory_error=inventory_error,
        )
    finally:
        await _maybe_await(login.close())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record_inventory(state: dict[str, Any], inventory: DeviceInventory, when: str) -> None:
    state["device_count"] = inventory.total
    state["echo_count"] = len(inventory.echos)
    state["smart_home_count"] = len(inventory.appliances)
    state["last_verified_at"] = when


def _give_tokens(login: Any, email: str) -> None:
    """Hand the stored refresh token to alexapy, so an expired session renews itself."""
    from navig_alexa import home  # noqa: PLC0415 - home builds on this module

    tokens = home.load_tokens()
    if tokens.get("email") != email:
        return
    for name in ("access_token", "refresh_token", "expires_in", "mac_dms", "uuid"):
        if tokens.get(name):
            setattr(login, name, tokens[name])


async def open_session(*, domain: str = "", email: str = "") -> Any:
    """Return a logged-in ``AlexaLogin`` from the stored cookies, or raise clearly.

    This never prompts: it is the path used by ``devices``, ``announce`` and
    ``routines``. When the session has expired the operator is told to re-run
    ``navig alexa login``.
    """
    alexapy = load_alexapy()
    stored = stored_session()
    if stored is None:
        raise AmpLoginRequired(
            "No Amazon session is stored for the Alexa Media Player.",
            "run: navig alexa login",
        )
    selected = (email or stored.email).strip()
    chosen_domain = validate_domain(domain or stored.domain)
    login = _create_login(alexapy, email=selected, password="", domain=chosen_domain)
    _give_tokens(login, selected)
    try:
        cookies = await _maybe_await(login.load_cookie()) or {}
    except Exception as exc:  # noqa: BLE001 - an unreadable cookie file is a login problem
        await _maybe_await(login.close())
        raise AmpLoginRequired(
            "The stored Amazon session could not be read.",
            f"run: navig alexa login  ({sanitize_error(type(exc).__name__)})",
        ) from exc
    if not isinstance(cookies, dict):
        cookies = {}
    try:
        await _maybe_await(login.login(cookies=cookies))
    except Exception as exc:  # noqa: BLE001 - expired/blocked session
        await _maybe_await(login.close())
        raise AmpLoginRequired(
            "The stored Amazon session was rejected.",
            f"run: navig alexa login  ({sanitize_error(exc)})",
        ) from exc
    status = dict(getattr(login, "status", None) or {})
    if not status.get("login_successful"):
        await _maybe_await(login.close())
        hint = "run: navig alexa login"
        if status.get("captcha_required") or status.get("securitycode_required"):
            hint = "Amazon now wants a captcha/2FA: run navig alexa login and complete it"
        raise AmpLoginRequired("The stored Amazon session has expired.", hint)
    return login


async def aclose(login: Any) -> None:
    """Close an ``AlexaLogin`` (sync or async ``close``, depending on the version)."""
    try:
        await _maybe_await(login.close())
    except Exception:  # noqa: BLE001 - closing must never mask the real result
        pass


async def fetch_inventory(login: Any, *, persist: bool = True) -> DeviceInventory:
    """Every Echo device and every smart-home appliance the account exposes."""
    alexapy = load_alexapy()
    try:
        raw_devices = await _maybe_await(alexapy.AlexaAPI.get_devices(login))
    except Exception as exc:  # noqa: BLE001 - alexapy decorators normally swallow these
        raise AmpError(
            "Alexa did not return the device list.",
            f"the session may be stale: run navig alexa login ({sanitize_error(exc)})",
        ) from exc
    echos = normalize_echo_devices(raw_devices)
    if not echos and raw_devices is None:
        raise AmpError(
            "Alexa did not return the device list.",
            "the session may be stale: run navig alexa login",
        )
    appliances: list[DeviceRow] = []
    smart_home_error = ""
    for method_name in ("get_network_details", "get_devices_gql"):
        method = getattr(alexapy.AlexaAPI, method_name, None)
        if method is None:
            continue
        try:
            raw_network = await _maybe_await(method(login))
        except Exception as exc:  # noqa: BLE001
            smart_home_error = sanitize_error(exc)
            continue
        if raw_network:
            appliances = normalize_smart_home(raw_network)
            if appliances:
                smart_home_error = ""
                break
        if not smart_home_error:
            smart_home_error = (
                "this alexapy version returned no smart-home appliance list "
                "(Echo devices are still listed)"
            )
    inventory = DeviceInventory(
        echos=echos, appliances=appliances, smart_home_error=smart_home_error
    )
    if persist:
        state = load_state()
        state.setdefault("email", str(getattr(login, "email", "") or ""))
        state.setdefault("amazon_domain", str(getattr(login, "url", "") or DEFAULT_DOMAIN))
        _record_inventory(state, inventory, _now())
        save_state(state)
    return inventory


def resolve_targets(
    echos: list[DeviceRow],
    targets: Iterable[str],
    *,
    all_devices: bool = False,
) -> list[DeviceRow]:
    """Resolve spoken/machine names to Echo rows; unique-substring matching, no guessing."""
    if not echos:
        raise AmpError(
            "No Echo devices were found on this Amazon account.",
            "check the account with navig alexa devices",
        )
    requested = [str(target).strip() for target in targets if str(target).strip()]
    if all_devices:
        online = [row for row in echos if row.online is not False]
        return online or echos
    if not requested:
        online = [row for row in echos if row.online is not False]
        return [online[0] if online else echos[0]]
    chosen: list[DeviceRow] = []
    for target in requested:
        lowered = target.lower()
        exact = [
            row
            for row in echos
            if row.identifier.lower() == lowered or row.name.lower() == lowered
        ]
        matches = exact or [row for row in echos if lowered in row.name.lower()]
        if not matches:
            names = ", ".join(row.name for row in echos[:8])
            raise AmpError(
                f"No Echo device matches {target!r}.",
                f"available: {names}",
            )
        if len(matches) > 1:
            names = ", ".join(row.name for row in matches[:8])
            raise AmpError(
                f"{target!r} matches {len(matches)} Echo devices.",
                f"be specific: {names}",
            )
        if matches[0] not in chosen:
            chosen.append(matches[0])
    return chosen


async def announce(
    login: Any,
    *,
    message: str,
    devices: Iterable[str] = (),
    all_devices: bool = False,
    method: str = "announce",
    inventory: DeviceInventory | None = None,
) -> AnnounceResult:
    """Speak *message* on the chosen Echo speakers, reporting every device separately."""
    text = " ".join(str(message or "").split())
    if not text:
        raise AmpError("There is nothing to announce.", "pass a sentence to speak")
    if len(text) > ANNOUNCE_MAX_CHARS:
        raise AmpError(
            f"That announcement is {len(text)} characters; the limit is {ANNOUNCE_MAX_CHARS}.",
            "shorten it",
        )
    normalised_method = (method or "announce").strip().lower()
    if normalised_method not in ("announce", "tts"):
        raise AmpError(
            f"Unknown announce method {method!r}.", "use --method announce (beeps) or tts"
        )
    alexapy = load_alexapy()
    inv = inventory or await fetch_inventory(login)
    targets = resolve_targets(inv.echos, devices, all_devices=all_devices)
    locale = locale_for_domain(str(getattr(login, "url", "") or ""))
    rows: list[AnnounceRow] = []
    for row in targets:
        try:
            api = alexapy.AlexaAPI(_TargetDevice(row, locale=locale), login)
            if normalised_method == "tts":
                await _maybe_await(api.send_tts(text, targets=[row.identifier], queue_delay=0))
            else:
                await _maybe_await(
                    api.send_announcement(
                        text, method="all", targets=[row.identifier], queue_delay=0
                    )
                )
            rows.append(AnnounceRow(device=row.name, ok=True))
        except AmpError:
            raise
        except Exception as exc:  # noqa: BLE001 - one speaker failing must not hide the rest
            rows.append(
                AnnounceRow(device=row.name, ok=False, error=sanitize_error(exc) or "announce failed")
            )
    return AnnounceResult(message=text, method=normalised_method, rows=rows)


async def fetch_routines(login: Any) -> list[RoutineRow]:
    """The Alexa routines (automations) exposed by alexapy, or an honest limitation."""
    alexapy = load_alexapy()
    getter = getattr(alexapy.AlexaAPI, "get_automations", None)
    if getter is None:
        raise AmpUnsupported(
            "This alexapy version does not expose Alexa routines.",
            "update with: pip install -U alexapy",
        )
    try:
        raw = await _maybe_await(getter(login))
    except Exception as exc:  # noqa: BLE001
        raise AmpError(
            "Alexa did not return the routine list.",
            f"the session may be stale: run navig alexa login ({sanitize_error(exc)})",
        ) from exc
    if raw is None:
        raise AmpUnsupported(
            "Alexa returned no routine data.",
            "the session may be stale: run navig alexa login, then retry",
        )
    rows = normalize_routines(raw)
    if not rows:
        raise AmpUnsupported(
            "No Alexa routines were found on this account.",
            "create one in the Alexa app; alexapy only sees routines Amazon exposes",
        )
    return rows


async def run_routine(login: Any, name: str) -> RoutineRun:
    """Trigger one Alexa routine by name or by its voice phrase."""
    wanted = " ".join(str(name or "").split())
    if not wanted:
        raise AmpError("Which routine?", "run navig alexa routines to list them")
    routines = await fetch_routines(login)
    lowered = wanted.lower()
    match = next((row for row in routines if row.name.lower() == lowered), None)
    if match is None:
        match = next((row for row in routines if row.utterance.lower() == lowered), None)
    if match is None:
        matches = [row for row in routines if lowered in row.name.lower()]
        if len(matches) == 1:
            match = matches[0]
        else:
            names = ", ".join(row.name for row in routines[:8])
            hint = f"available: {names}"
            if len(matches) > 1:
                hint = f"be specific: {', '.join(row.name for row in matches[:8])}"
            raise AmpError(f"No routine matches {name!r}.", hint)
    if not match.utterance:
        trigger = match.trigger or "non-voice trigger"
        raise AmpUnsupported(
            f"Routine {match.name!r} has no voice phrase ({trigger}).",
            "alexapy can only start utterance-triggered routines; give it a voice "
            "trigger in the Alexa app, or run it from the app",
        )
    inventory = await fetch_inventory(login, persist=False)
    if not inventory.echos:
        raise AmpUnsupported(
            "Starting a routine needs at least one Echo on the account.",
            "add/show an Echo in the Alexa app, then retry",
        )
    alexapy = load_alexapy()
    api = alexapy.AlexaAPI(
        _TargetDevice(inventory.echos[0], locale=locale_for_domain(str(login.url))), login
    )
    try:
        await _maybe_await(api.run_routine(match.utterance, queue_delay=0))
    except AmpError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AmpError(
            "Alexa did not start the routine.",
            sanitize_error(exc) or "retry; the session may be stale",
        ) from exc
    return RoutineRun(name=match.name, utterance=match.utterance)


def settings_domain(settings: Settings | None = None) -> str:
    """The configured Amazon marketplace domain (``alexa.amazon_domain``)."""
    cfg = settings or Settings.load()
    configured = str(getattr(cfg, "amazon_domain", "") or "").strip()
    return validate_domain(configured or DEFAULT_DOMAIN)


__all__ = [
    "AmpError",
    "AmpLoginFailed",
    "AmpLoginRequired",
    "AmpUnavailable",
    "AmpUnsupported",
    "AnnounceResult",
    "AnnounceRow",
    "DeviceInventory",
    "DeviceRow",
    "INSTALL_HINT",
    "LoginResult",
    "RoutineRow",
    "RoutineRun",
    "StoredSession",
    "aclose",
    "alexapy_version",
    "announce",
    "fetch_inventory",
    "fetch_routines",
    "load_alexapy",
    "load_state",
    "locale_for_domain",
    "login_interactive",
    "masked_email",
    "normalize_echo_devices",
    "normalize_routines",
    "normalize_smart_home",
    "open_session",
    "resolve_targets",
    "run_routine",
    "save_state",
    "sanitize_error",
    "secure_session_dir",
    "session_dir",
    "session_status",
    "settings_domain",
    "stored_session",
    "validate_domain",
]
