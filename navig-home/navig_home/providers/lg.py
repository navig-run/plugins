"""LG ThinQ appliances — washer, dryer and dishwasher.

Two backends, because LG has two clouds and they do different things:

* **Legacy SmartThinQ (``wideq``)** — reverse-engineered OAuth client. It can log in
  with the owner's LG account and read washer/dryer/dishwasher status (state, remaining
  and initial time, course, error). It is **read-only here**: the legacy control surface
  is model-specific and unverified on this hardware, so NAVIG does not guess at it.
  Status also has a real limitation: the legacy API only reports state through a short
  *monitoring session*, so a snapshot means start-monitor → poll a few times → stop.
  If the appliance does not answer, that is reported honestly rather than invented.

  > ``wideq`` on stock PyPI is 1.5.0 from 2020, and LG's 2026 OAuth endpoints may reject
  > it: this backend is **not** claimed as verified against the owner's account. If the
  > stock package fails sign-in, install the maintained community fork
  > (``ollo69/wideq``) from its repository — ``navig-home[lg]`` deliberately names the
  > real PyPI package so the install hint stays truthful.
* **ThinQ Connect (``thinqconnect``)** — LG's official API with a Personal Access Token
  (PAT). It reads state and controls the cycle where the model's profile exposes it
  (``start`` / ``pause`` / ``stop``). The PAT is a secret: it lives in the NAVIG vault
  (``navig home connect lg``) or in ``NAVIG_LG_PAT``, never in YAML.

Nothing here puts a token, URL query string or LG password on screen. The only stored
secret is the OAuth refresh token, at ``~/.navig/lg/session.json`` with owner-only
permissions; ``navig home lg logout`` deletes it.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import os
import time
import uuid
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from navig_home import paths
from navig_home.errors import NotConfigured, UsageError
from navig_home.providers.base import ProviderError, Readiness, credential

SESSION_VERSION = 1
DEFAULT_COUNTRY = "FR"
PAT_ENV = "NAVIG_LG_PAT"
PAT_URL = "https://connect-pat.lgthinq.com"
#: LG throttles its device-status APIs: a 300 s floor, and a 24 h ban below it.
MIN_POLL_SECONDS = 300.0
SUPPORTED_KINDS = ("washer", "dryer", "dishwasher")
LEGACY_HINT = (
    "LG ThinQ has no local API: these appliances answer only through LG's cloud. "
    "For status run `navig home lg login --country FR`; for control create a ThinQ "
    f"Connect PAT at {PAT_URL} and set {PAT_ENV}"
)

_EXTRA = "lg"
_CONTROL_EXTRA = "lg-control"

_LANGUAGES = {
    "FR": "fr-FR", "GB": "en-GB", "US": "en-US", "DE": "de-DE", "IT": "it-IT",
    "ES": "es-ES", "NL": "nl-NL", "BE": "nl-BE", "PL": "pl-PL", "SE": "sv-SE",
    "KR": "ko-KR", "JP": "ja-JP", "CN": "zh-CN", "TW": "zh-TW", "IN": "en-IN",
    "AU": "en-AU", "CA": "en-CA", "BR": "pt-BR", "MX": "es-MX",
}

_TYPE_NUMBERS = {201: "washer", 202: "dryer", 204: "dishwasher"}
_TYPE_NAMES = {
    "WASHER": "washer",
    "DRYER": "dryer",
    "DISHWASHER": "dishwasher",
    "DISH_WASHER": "dishwasher",
    "WASHCOMBO_MAIN": "washer",
    "WASHCOMBO_MINI": "washer",
    "WASHTOWER": "washer",
    "WASHTOWER_WASHER": "washer",
    "WASHTOWER_DRYER": "dryer",
}

#: Legacy enum name / readable text → one of the canonical states below.
_STATE_MAP: dict[str, str] = {
    "running": "running", "run": "running", "washing": "running",
    "rinsing": "running", "drying": "running", "spinning": "running",
    "prewash": "running", "pre_wash": "running", "detecting": "running",
    "paused": "paused", "pause": "paused",
    "finished": "finished", "complete": "finished", "completed": "finished",
    "end": "finished",
    "off": "off", "power_off": "off",
    "initial": "standby", "standby": "standby",
    "error": "error", "error_auto_off": "error",
    "reserve": "scheduled", "scheduled": "scheduled",
}

_LABELS = {
    "running": "Running",
    "paused": "Paused",
    "finished": "Finished",
    "off": "Off",
    "standby": "Standby",
    "scheduled": "Scheduled",
    "error": "Error",
    "unknown": "Unknown",
}

_COMMANDS = {"start": "START", "pause": "PAUSE", "stop": "STOP"}

_CONTROL_PROPERTIES = {
    "washer": ("operation", "washerOperationMode"),
    "dryer": ("operation", "dryerOperationMode"),
    "dishwasher": ("operation", "dishWasherOperationMode"),
}


# ── optional imports ─────────────────────────────────────────────────────


def _load(name: str, *, extra: str, purpose: str) -> Any:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        raise NotConfigured(
            f"{purpose} needs the optional {name} package ({name} is not installed)",
            f'install it with: pip install "navig-home[{extra}]"',
        ) from exc


def _wideq() -> Any:
    return _load("wideq", extra=_EXTRA, purpose="LG ThinQ status")


def _thinq_module() -> Any:
    return _load("thinqconnect", extra=_CONTROL_EXTRA, purpose="LG ThinQ Connect control")


def wideq_installed() -> bool:
    return importlib.util.find_spec("wideq") is not None


def thinq_installed() -> bool:
    return importlib.util.find_spec("thinqconnect") is not None


# ── session store ────────────────────────────────────────────────────────


def session_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else paths.lg_session_path()


def language_for(country: str) -> str:
    return _LANGUAGES.get(str(country or "").upper(), "en-US")


def read_session(path: Path | None = None) -> dict[str, Any] | None:
    """The stored OAuth session (refresh token included); never logged or printed."""
    target = session_path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None
    if not text.strip():
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get("refresh_token"):
        return None
    return data


def session_summary(path: Path | None = None) -> dict[str, Any]:
    """What a table may show: existence, country and time — never the token."""
    data = read_session(path)
    if not data:
        return {"stored": False}
    summary = {
        "stored": True,
        "country": data.get("country", DEFAULT_COUNTRY),
        "language": data.get("language", ""),
        "backend": "wideq",
    }
    if data.get("saved_at"):
        summary["saved_at"] = data["saved_at"]
    return summary


def write_session(refresh_token: str, *, country: str = DEFAULT_COUNTRY,
                  language: str = "", path: Path | None = None) -> Path:
    token = str(refresh_token or "").strip()
    if not token:
        raise NotConfigured("the LG sign-in returned no refresh token",
                            "run `navig home lg login --country FR` again")
    target = session_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:  # pragma: no cover - Windows advisory
        pass
    payload = {
        "version": SESSION_VERSION,
        "country": str(country or DEFAULT_COUNTRY).upper(),
        "language": str(language or language_for(country)),
        "refresh_token": token,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    temporary = target.with_suffix(target.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, indent=1, sort_keys=True))
    os.replace(temporary, target)
    try:
        os.chmod(target, 0o600)
    except OSError:  # pragma: no cover - Windows advisory
        pass
    return target


def clear_session(path: Path | None = None) -> bool:
    target = session_path(path)
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False


# ── PAT / readiness ──────────────────────────────────────────────────────


def pat_token() -> str:
    return credential("home/lg/token", (PAT_ENV,), "lg.token")


def account_country() -> str:
    """The LG account's country: the setting, else the one of the stored sign-in."""
    return (credential("home/lg/country", ("NAVIG_LG_COUNTRY",), "lg.country")
            or str((read_session() or {}).get("country") or DEFAULT_COUNTRY)).upper()


def active_backend() -> str:
    """Which backend a read would use now: ``thinq`` when a PAT is set, else ``wideq``."""
    if pat_token() and thinq_installed():
        return "thinq"
    if wideq_installed() and read_session():
        return "wideq"
    return ""


def ready() -> Readiness:
    pat = pat_token()
    session = read_session()
    if pat:
        if not thinq_installed():
            return Readiness(
                "lg", False, "an LG token is set but thinqconnect is not installed",
                f'install it with: pip install "navig-home[{_CONTROL_EXTRA}]"')
        detail = "ThinQ Connect token"
        if wideq_installed() and session:
            detail += " + legacy session"
        return Readiness("lg", True, detail, "")
    if session:
        if not wideq_installed():
            return Readiness(
                "lg", False, "an LG sign-in is stored but wideq is not installed",
                f'install it with: pip install "navig-home[{_EXTRA}]"')
        return Readiness(
            "lg", True, f"legacy LG sign-in (country {session.get('country', '?')}) "
                        "— status only, no control",
            "for control, connect with a ThinQ token: navig home connect lg")
    return Readiness(
        "lg", False, "no LG sign-in and no ThinQ Connect PAT",
        f"create a token at {PAT_URL}, then: navig home connect lg",
    )


def check() -> dict[str, Any]:
    """``providers --check``: one live read through whichever backend is configured."""
    backend = active_backend()
    if backend == "thinq":
        devices = list_thinq_devices()
        return {"message": f"ThinQ Connect PAT · {len(devices)} device(s)"}
    if backend == "wideq":
        devices = list_wideq_devices()
        return {"message": f"legacy LG sign-in · {len(devices)} device(s)"}
    raise NotConfigured("the LG provider is not signed in", LEGACY_HINT)


# ── sign-in ──────────────────────────────────────────────────────────────


def _default_prompt() -> str:
    return input("Paste the final lg.com redirect URL: ").strip()


def _auth_class(wideq: Any) -> Any:
    auth = getattr(wideq, "Auth", None)
    if auth is not None:
        return auth
    core = getattr(wideq, "core", None)
    if core is not None and hasattr(core, "Auth"):
        return core.Auth
    raise ProviderError("this wideq build exposes no Auth helper",
                        "install a supported wideq (1.5.0 or newer)")


def login(
    country: str = DEFAULT_COUNTRY,
    language: str = "",
    *,
    prompt: Callable[[], str] | None = None,
    opener: Callable[[str], Any] | None = None,
    on_url: Callable[[str], None] | None = None,
    wideq_module: Any = None,
    session_file: Path | None = None,
) -> dict[str, Any]:
    """Interactive OAuth: open LG's sign-in, take the redirected URL, store the token.

    Only the refresh token is stored. The access token and the callback URL (which carries
    tokens in its query string) are never printed or logged.
    """
    wideq = wideq_module or _wideq()
    country = str(country or DEFAULT_COUNTRY).upper()
    language = str(language or language_for(country))
    client = wideq.Client(country=country, language=language)
    gateway = client.gateway
    url = gateway.oauth_url()
    if on_url is not None:
        on_url(url)
    open_url = opener or webbrowser.open
    open_url(url)
    ask = prompt or _default_prompt
    callback = str(ask() or "").strip()
    if not callback:
        raise UsageError(
            "no LG redirect URL was pasted, so the sign-in cannot be completed",
            "open the URL again with `navig home lg login --country FR`")
    try:
        auth = _auth_class(wideq).from_url(gateway, callback)
    except (KeyError, IndexError, ValueError) as exc:
        raise ProviderError(
            "that redirect URL does not contain the LG access/refresh tokens",
            "copy the complete URL from the browser after signing in to lg.com") from exc
    refresh_token = str(getattr(auth, "refresh_token", "") or "")
    if not refresh_token:
        raise ProviderError("LG returned no refresh token",
                            "run `navig home lg login --country FR` again")
    try:
        probe = wideq.Client.from_token(refresh_token, country, language)
        devices = list(probe.devices)
    except Exception as exc:  # noqa: BLE001 - any wideq failure means the token is unusable
        raise ProviderError(
            f"the LG sign-in could not be verified: {str(exc)[:160]}",
            "check the LG account and region, then run `navig home lg login` again") from exc
    store = write_session(refresh_token, country=country, language=language,
                          path=session_file)
    return {"ok": True, "country": country, "language": language,
            "devices": len(devices), "url": url, "session": str(store)}


def logout(session_file: Path | None = None) -> dict[str, Any]:
    removed = clear_session(session_file)
    return {"ok": True, "removed": removed,
            "session": str(session_path(session_file))}


# ── normalization ────────────────────────────────────────────────────────


def kind_of(value: Any) -> str:
    """Map a wideq DeviceType enum / integer / ThinQ ``DEVICE_*`` string to an LG kind."""
    if value is None:
        return "other"
    if isinstance(value, bool):
        return "other"
    if isinstance(value, int):
        return _TYPE_NUMBERS.get(value, "other")
    name = getattr(value, "name", None) or str(value)
    token = str(name).upper().replace("DEVICE_", "").replace("-", "_")
    return _TYPE_NAMES.get(token, "other")


def canonical_state(text: Any, error: str = "") -> str:
    if str(error or "").strip():
        return "error"
    token = str(text or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not token:
        return "unknown"
    for key in sorted(_STATE_MAP, key=len, reverse=True):
        if key in token:
            return _STATE_MAP[key]
    return token


def _minutes(hours: Any, minutes: Any) -> int | None:
    try:
        return int(hours or 0) * 60 + int(minutes or 0)
    except (TypeError, ValueError):
        return None


def format_minutes(value: Any) -> str:
    if not isinstance(value, int) or value < 0:
        return "—"
    hours, minutes = divmod(value, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m"


def _state_payload(*, kind: str, raw_state: str, error: str = "", remaining: Any = None,
                   initial: Any = None, course: str = "", mode: str = "",
                   backend: str = "", model: str = "", extra: dict[str, Any] | None = None
                   ) -> dict[str, Any]:
    state = canonical_state(raw_state, error)
    power = "on" if state in ("running", "paused", "finished", "scheduled", "error") else "off"
    attributes: dict[str, Any] = {
        "label": _LABELS.get(state, state.title() if state else "Unknown"),
        "state": state,
        "raw_state": raw_state,
        "remaining": format_minutes(remaining),
        "remaining_minutes": remaining,
        "initial_minutes": initial,
        "course": course,
        "mode": mode,
        "error": error,
        "kind": kind,
        "backend": backend,
    }
    if model:
        attributes["model"] = model
    if extra:
        attributes.update(extra)
    return {
        "provider": "lg",
        "power": power,
        "state": state,
        "remaining_minutes": remaining,
        "attributes": attributes,
    }


def _device_row(*, device_id: str, name: str, kind: str, model: str = "",
                type_name: str = "", backend: str) -> dict[str, Any]:
    return {"id": device_id, "name": name or device_id, "kind": kind,
            "model": model, "type": type_name, "backend": backend}


def normalize_wideq_device(info: Any) -> dict[str, Any]:
    type_value = getattr(info, "type", None)
    return _device_row(
        device_id=str(getattr(info, "id", "") or ""),
        name=str(getattr(info, "name", "") or ""),
        kind=kind_of(type_value),
        model=str(getattr(info, "model_id", "") or ""),
        type_name=str(getattr(type_value, "name", type_value) or ""),
        backend="wideq",
    )


def normalize_thinq_device(entry: dict[str, Any]) -> dict[str, Any]:
    info = entry.get("deviceInfo") or {}
    if not isinstance(info, dict):
        info = {}
    type_name = str(info.get("deviceType") or "")
    return _device_row(
        device_id=str(entry.get("deviceId") or ""),
        name=str(info.get("alias") or info.get("modelName") or ""),
        kind=kind_of(type_name),
        model=str(info.get("modelName") or ""),
        type_name=type_name,
        backend="thinq",
    )


def normalize_devices(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Wideq/ThinQ rows → one list, sorted by kind then name, only LG appliances."""
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for row in rows:
        if not row.get("id") or row.get("kind") not in SUPPORTED_KINDS:
            continue
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        result.append(row)
    return sorted(result, key=lambda row: (row["kind"], row["name"].lower()))


# ── wideq reads ──────────────────────────────────────────────────────────


def _client_from_session(wideq: Any, session: dict[str, Any]) -> Any:
    try:
        return wideq.Client.from_token(session["refresh_token"],
                                       session.get("country", DEFAULT_COUNTRY),
                                       session.get("language") or
                                       language_for(session.get("country", "")))
    except Exception as exc:  # noqa: BLE001 - a revoked/expired token is a provider error
        raise ProviderError(
            f"the LG sign-in could not be refreshed: {str(exc)[:160]}",
            "the refresh token may be revoked; run `navig home lg login --country FR` "
            "again") from exc


def list_wideq_devices(session: dict[str, Any] | None = None,
                       wideq_module: Any = None) -> list[dict[str, Any]]:
    wideq = wideq_module or _wideq()
    store = session if session is not None else read_session()
    if not store:
        raise NotConfigured("no LG sign-in is stored",
                            "run `navig home lg login --country FR` first")
    client = _client_from_session(wideq, store)
    return normalize_devices([normalize_wideq_device(info)
                              for info in list(client.devices)])


def _wideq_device(client: Any, device: Any) -> Any:
    wanted = str(getattr(device, "dev_id", "") or "")
    if not wanted:
        raise NotConfigured(
            f"the inventory entry {getattr(device, 'id', '?')!r} has no LG device id",
            "run `navig home lg devices`, then set --dev-id on the device "
            "(or add it with `navig home add ... --provider lg --dev-id <id>`)")
    try:
        found = client.get_device_obj(wanted)
    except Exception as exc:  # noqa: BLE001 - wideq raises several shapes on lookup errors
        raise ProviderError(f"LG device lookup failed: {str(exc)[:160]}",
                            "check the id with `navig home lg devices`") from exc
    if found is None:
        raise ProviderError(
            f"the LG account has no device with id {wanted!r}",
            "run `navig home lg devices` and use one of the listed ids")
    return found


def wideq_status(device: Any, *, attempts: int = 5, delay: float = 1.0,
                 sleep: Callable[[float], None] = time.sleep,
                 wideq_module: Any = None) -> dict[str, Any]:
    """One-shot status through the legacy monitor: start → poll → stop."""
    wideq = wideq_module or _wideq()
    store = read_session()
    if not store:
        raise NotConfigured("no LG sign-in is stored",
                            "run `navig home lg login --country FR` first")
    client = _client_from_session(wideq, store)
    target = _wideq_device(client, device)
    status = None
    try:
        target.monitor_start()
        for attempt in range(max(1, attempts)):
            status = target.poll()
            if status is not None:
                break
            if attempt < attempts - 1:
                sleep(delay)
    finally:
        try:
            target.monitor_stop()
        except Exception:  # noqa: BLE001 - stopping a dead monitor is best effort
            pass
    if status is None:
        raise ProviderError(
            "LG did not report status through the legacy monitoring session",
            "the appliance may be off or not answering LG's cloud; the legacy API only "
            "reports state while a short monitor is running — try again, or use a ThinQ "
            f"Connect PAT ({PAT_ENV})")
    raw_state = getattr(getattr(status, "state", None), "name", None)
    if raw_state is None:
        raw_state = str(getattr(status, "state", "") or "")
    error = str(getattr(status, "error", "") or "")
    readable = str(getattr(status, "readable_state", "") or
                   getattr(status, "readable_process", "") or "")
    remaining = getattr(status, "remaining_time", None)
    initial = getattr(status, "initial_time", None)
    course = str(getattr(status, "course", "") or "")
    smart = str(getattr(status, "smart_course", "") or "")
    kind = kind_of(getattr(getattr(target, "device", None), "type", None))
    payload = _state_payload(
        kind=kind, raw_state=readable or str(raw_state),
        error=error, remaining=remaining, initial=initial,
        course=course, mode=smart, backend="wideq",
        model=str(getattr(getattr(target, "device", None), "model_id", "") or ""),
        extra={"previous_state": str(getattr(getattr(status, "previous_state", None),
                                          "name", "") or "")},
    )
    if raw_state:
        payload["attributes"]["raw_state"] = str(raw_state)
    return payload


# ── ThinQ Connect (PAT) reads and control ────────────────────────────────


def client_id() -> str:
    """A stable, anonymous ThinQ Connect client id (never a token, safe to reuse)."""
    seed = f"navig-home-lg:{os.environ.get('COMPUTERNAME') or os.uname().nodename}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, seed))


def _run_thinq(module: Any, token: str, country: str,
               action: Callable[[Any], Any]) -> Any:
    """Run one ThinQ Connect call in a fresh aiohttp session and return its response."""

    async def main() -> Any:
        import aiohttp  # noqa: PLC0415 - thinqconnect already depends on it

        async with aiohttp.ClientSession() as session:
            api = module.ThinQApi(
                session=session,
                access_token=token,
                country_code=str(country or DEFAULT_COUNTRY).upper(),
                client_id=client_id(),
            )
            return await action(api)

    try:
        return asyncio.run(main())
    except ImportError as exc:  # pragma: no cover - thinqconnect pulls aiohttp
        raise NotConfigured(
            "ThinQ Connect needs aiohttp (it ships with the thinqconnect extra)",
            f'install it with: pip install "navig-home[{_CONTROL_EXTRA}]"') from exc
    except Exception as exc:  # noqa: BLE001 - API/SDK errors become one honest failure
        code = getattr(exc, "code", "")
        name = getattr(exc, "error_name", "")
        detail = f"{name} ({code}) - {getattr(exc, 'message', '')}".strip(" -")
        if code == "1103" or name in ("INVALID_TOKEN", "INVALID_TOKEN_AGAIN"):
            raise ProviderError(
                "LG rejected the ThinQ Connect PAT",
                f"create a new token at {PAT_URL}, then: navig home connect lg") from exc
        raise ProviderError(
            f"ThinQ Connect call failed: {detail or str(exc)[:180]}",
            "check the LG account region and that the appliance is online") from exc


def _thinq_context() -> tuple[Any, str, str]:
    token = pat_token()
    if not token:
        raise NotConfigured(
            "LG control needs a ThinQ Connect Personal Access Token",
            f"create one at {PAT_URL}, then: navig home connect lg")
    module = _thinq_module()
    return module, token, account_country()


def list_thinq_devices(*, token: str | None = None, country: str | None = None,
                       module: Any = None) -> list[dict[str, Any]]:
    module = module or _thinq_module()
    value = token or pat_token()
    if not value:
        raise NotConfigured("no ThinQ Connect PAT is set",
                            f"create one at {PAT_URL}, then: navig home connect lg")
    region = country or account_country()
    rows = _run_thinq(module, value, region,
                      lambda api: api.async_get_device_list()) or []
    return normalize_devices([normalize_thinq_device(entry)
                              for entry in rows if isinstance(entry, dict)])


def _match_thinq(rows: list[dict[str, Any]], device: Any) -> dict[str, Any]:
    wanted = str(getattr(device, "dev_id", "") or "")
    name = str(getattr(device, "name", "") or "").strip().lower()
    for row in rows:
        if wanted and row["id"] == wanted:
            return row
    for row in rows:
        if name and row["name"].strip().lower() == name:
            return row
    if wanted:
        raise ProviderError(
            f"ThinQ Connect does not list device id {wanted!r}",
            "the legacy (wideq) id and the ThinQ Connect id can differ — run "
            "`navig home lg devices` and use a listed id; also check the PAT's region")
    raise ProviderError(
        f"no ThinQ Connect device matches {getattr(device, 'id', '?')!r}",
        "note the device name in the LG app, then set it on the inventory device "
        "(`navig home add ... --replace`) or use the listed --dev-id")


def thinq_status(device: Any, *, token: str | None = None, country: str | None = None,
                 module: Any = None) -> dict[str, Any]:
    value = token or pat_token()
    if not value:
        raise NotConfigured("no ThinQ Connect PAT is set",
                            f"create one at {PAT_URL}, then: navig home connect lg")
    region = country or account_country()
    list_options: dict[str, Any] = {"token": value, "country": region}
    if module is not None:
        list_options["module"] = module
    rows = list_thinq_devices(**list_options)
    target = _match_thinq(rows, device)
    module = module or _thinq_module()
    payload = _run_thinq(module, value, region,
                         lambda api: api.async_get_device_status(target["id"]))
    state = status_from_thinq(payload, kind=target["kind"],
                              model=target.get("model", ""))
    state["attributes"]["backend"] = "thinq"
    return state


def _flatten_thinq(payload: Any) -> tuple[dict[str, Any], str]:
    """ThinQ state responses are a dict, or a list of location-scoped resource dicts."""
    if isinstance(payload, list):
        merged: dict[str, Any] = {}
        location = ""
        for row in payload:
            if not isinstance(row, dict):
                continue
            if not location:
                location = str(((row.get("location") or {}).get("locationName"))
                               if isinstance(row.get("location"), dict)
                               else (row.get("locationName") or ""))
            for key, value in row.items():
                if key in ("location", "locationName"):
                    continue
                if isinstance(value, dict):
                    merged.setdefault(key, {}).update(value)
                else:
                    merged.setdefault(key, value)
        return merged, location
    if isinstance(payload, dict):
        location = str(((payload.get("location") or {}).get("locationName"))
                       if isinstance(payload.get("location"), dict)
                       else (payload.get("locationName") or ""))
        return payload, location
    return {}, ""


def status_from_thinq(payload: Any, *, kind: str = "", model: str = "") -> dict[str, Any]:
    data, _location = _flatten_thinq(payload)
    run = data.get("runState") or {}
    if not isinstance(run, dict):
        run = {}
    timer = data.get("timer") or {}
    if not isinstance(timer, dict):
        timer = {}
    operation = data.get("operation") or {}
    if not isinstance(operation, dict):
        operation = {}
    course_block = data.get("dishWashingCourse") or {}
    course = ""
    if isinstance(course_block, dict):
        course = str(course_block.get("currentDishWashingCourse") or "")
    mode = ""
    if isinstance(operation, dict):
        for value in operation.values():
            if isinstance(value, str) and value:
                mode = value
                break
    raw_state = str(run.get("currentState") or data.get("currentState") or "")
    error = str(run.get("error") or data.get("error") or data.get("errorMessage") or "")
    remaining = _minutes(timer.get("remainHour"), timer.get("remainMinute"))
    initial = _minutes(timer.get("totalHour"), timer.get("totalMinute"))
    if initial is None:
        initial = _minutes(timer.get("relativeHourToStop"),
                           timer.get("relativeMinuteToStop"))
    return _state_payload(
        kind=kind or "other", raw_state=raw_state, error=error,
        remaining=remaining, initial=initial, course=course, mode=mode,
        backend="thinq", model=model,
    )


def _profile_entries(profile: Any) -> list[tuple[str, str, str, dict[str, Any]]]:
    """Flatten a ThinQ profile into ``(location, resource, property, spec)`` rows."""
    entries: list[tuple[str, str, str, dict[str, Any]]] = []
    if not isinstance(profile, dict):
        return entries
    properties = profile.get("property")
    if properties is None and isinstance(profile.get("response"), dict):
        properties = profile["response"].get("property")
    if isinstance(properties, dict):
        for resource, props in properties.items():
            if isinstance(props, dict):
                for prop, spec in props.items():
                    if isinstance(spec, dict):
                        entries.append(("", str(resource), str(prop), spec))
    elif isinstance(properties, list):
        for block in properties:
            if not isinstance(block, dict):
                continue
            location = ""
            if isinstance(block.get("location"), dict):
                location = str(block["location"].get("locationName") or "")
            for resource, props in block.items():
                if resource in ("location", "property") or not isinstance(props, dict):
                    continue
                for prop, spec in props.items():
                    if isinstance(spec, dict):
                        entries.append((location, str(resource), str(prop), spec))
    return entries


def _writable_values(spec: dict[str, Any]) -> list[str]:
    values = spec.get("value")
    if isinstance(values, dict) and isinstance(values.get("w"), list):
        return [str(value) for value in values["w"]]
    return []


def control_plan(profile: Any, kind: str, command: str) -> dict[str, Any]:
    """Build the ThinQ Connect control payload, validated against the model's profile."""
    resource, prop = _CONTROL_PROPERTIES.get(kind, ("", ""))
    if not prop:
        raise ProviderError(f"LG {kind or 'device'} does not expose cycle control",
                            "only washer / dryer / dishwasher models support start/pause/stop")
    match = None
    for location, entry_resource, entry_prop, spec in _profile_entries(profile):
        if entry_prop != prop:
            continue
        writable = _writable_values(spec)
        if not writable:
            raise ProviderError(
                f"{prop} is read-only on this LG model",
                "remote cycle control is disabled — enable Remote Start on the appliance "
                "and check the ThinQ app")
        wanted = _COMMANDS[command]
        chosen = next((value for value in writable if value.upper() == wanted), None)
        if chosen is None:
            raise ProviderError(
                f"this LG {kind} does not accept {command.upper()} over ThinQ Connect "
                f"(supported: {', '.join(writable) or 'none'})",
                "start/pause/stop depend on the cycle selected on the appliance; choose a "
                "cycle and enable Remote Start first")
        match = (location, entry_resource, chosen)
        break
    if match is None:
        raise ProviderError(
            f"the LG {kind} profile does not expose the {prop} control",
            "this model has no remote cycle control through ThinQ Connect")
    location, resource, chosen = match
    payload: dict[str, Any] = {resource: {prop: chosen}}
    if location:
        payload = {"location": {"locationName": location}, **payload}
    return payload


def control(device: Any, command: str, *, token: str | None = None,
            country: str | None = None, module: Any = None) -> dict[str, Any]:
    """Send start/pause/stop through ThinQ Connect, after checking the model's profile."""
    action = str(command or "").strip().lower()
    if action not in _COMMANDS:
        raise UsageError(f"{action or 'no command'} is not an LG cycle command",
                         "use: navig home lg start|pause|stop <device>")
    module, value, region = _thinq_context()
    if token:
        value = token
    if country:
        region = str(country).upper()
    rows = list_thinq_devices(token=value, country=region, module=module)
    target = _match_thinq(rows, device)
    profile = _run_thinq(module, value, region,
                         lambda api: api.async_get_device_profile(target["id"]))
    payload = control_plan(profile, target["kind"], action)
    response = _run_thinq(
        module, value, region,
        lambda api: api.async_post_device_control(device_id=target["id"],
                                                  payload=payload))
    return {
        "ok": True,
        "provider": "lg",
        "device": getattr(device, "id", ""),
        "kind": target["kind"],
        "command": action,
        "payload": payload,
        "backend": "thinqconnect",
        "result": response,
    }


# ── provider interface ───────────────────────────────────────────────────


def devices(source: str = "auto", *, token: str | None = None,
            country: str | None = None) -> list[dict[str, Any]]:
    """List the LG appliances visible through whichever backend is signed in."""
    choice = str(source or "auto").strip().lower()
    if choice == "wideq":
        return list_wideq_devices()
    if choice == "thinq":
        return list_thinq_devices(token=token, country=country)
    if active_backend() == "thinq":
        return list_thinq_devices(token=token or pat_token(), country=country)
    if read_session():
        return list_wideq_devices()
    raise NotConfigured(
        "the LG provider is not signed in",
        f"create a token at {PAT_URL}, then: navig home connect lg")


def state(device: Any) -> dict[str, Any]:
    """Status through the PAT when set, else the legacy OAuth session.

    ThinQ Connect lists devices under its own ids; when the inventory's ``dev_id`` is the
    legacy id, the alias is used to find the same appliance. A failure on the preferred
    backend falls back to the other one rather than hiding a working path.
    """
    if pat_token() and thinq_installed():
        try:
            return thinq_status(device)
        except NotConfigured:
            raise
        except ProviderError:
            if not (wideq_installed() and read_session()):
                raise
    if read_session() and wideq_installed():
        return wideq_status(device)
    raise NotConfigured(
        f"LG status for {getattr(device, 'id', '?')!r} needs an LG sign-in",
        "run `navig home connect lg` with a ThinQ Connect token")


def power(device: Any, on: bool) -> dict[str, Any]:
    return control(device, "start" if on else "stop")


def toggle(device: Any) -> dict[str, Any]:
    current = state(device)
    return power(device, current.get("power") != "on")


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    action = str(command.get("command") or command.get("action") or "").strip().lower()
    if action:
        return control(device, action)
    raise ProviderError(
        "LG appliances accept start/pause/stop; they do not take arbitrary set commands",
        "use `navig home lg start|pause|stop <device>`")


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    raise ProviderError(
        f"{getattr(device, 'id', '?')} is not a vacuum",
        "use `navig home vacuum <device> ...` for robot vacuums")
