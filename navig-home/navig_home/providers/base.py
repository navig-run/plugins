"""Shared provider plumbing: credentials by reference, readiness, one HTTP helper.

A credential is read from the NAVIG vault first (labels start with ``home/``), then from
an environment variable, then from the operator's NAVIG config — never from the inventory
file — and is only ever printed masked (``sk-a…9f2c``) or not at all.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from navig_home.errors import HomeError, NotConfigured


class ProviderError(HomeError):
    """The provider was asked to act and the action failed (exit 1)."""


@dataclass
class Readiness:
    """Whether one provider can act, in the operator's language."""

    provider: str
    ready: bool
    detail: str = ""
    hint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "ready": self.ready,
            "detail": self.detail,
            "hint": self.hint,
        }


# ── config + environment ─────────────────────────────────────────────────


def config_path() -> Path:
    override = os.environ.get("NAVIG_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser() / "config.yaml"
    return Path.home() / ".navig" / "config.yaml"


def config_value(key: str) -> str:
    """Read ``a.b.c`` from NAVIG's ``config.yaml``; "" when absent or unreadable."""
    try:
        import yaml  # noqa: PLC0415 - optional at import time in a stripped install
    except ImportError:  # pragma: no cover
        return ""
    try:
        text = config_path().read_text(encoding="utf-8")
    except OSError:
        return ""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return ""
    node: Any = data
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return ""
        node = node[part]
    if isinstance(node, (list, tuple)):
        return str(node[0]) if node else ""
    return "" if node is None else str(node)


def env_or_config(env_names: tuple[str, ...], config_key: str) -> str:
    for name in env_names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return config_value(config_key).strip()


def _vault() -> Any:
    from navig_vault.core import get_vault  # noqa: PLC0415 - shared vault, optional

    return get_vault()


def vault_secret(label: str) -> str:
    """One secret from the navig vault, or "" — never logged."""
    try:
        secret = _vault().get_secret(label)
        return (secret.reveal() if hasattr(secret, "reveal") else str(secret or "")).strip()
    except Exception:  # noqa: BLE001 - absent or locked vault: the caller has other sources
        return ""


def store_secret(label: str, value: str) -> None:
    """Keep one secret in the navig vault; a failure is an error, never a silent loss."""
    try:
        # The shape `navig vault set` writes: a bare "123456" would come back as a number.
        _vault().put(label, json.dumps({"value": value}).encode("utf-8"), provider="home")
    except Exception as exc:  # noqa: BLE001 - every vault failure means "not saved"
        raise NotConfigured(
            f"the NAVIG vault did not accept the credential ({type(exc).__name__})",
            "check it with `navig vault status`, then connect again") from exc


def forget_secret(label: str) -> bool:
    try:
        return bool(_vault().delete(label))
    except Exception:  # noqa: BLE001 - nothing stored under that label
        return False


def credential(label: str, env_names: tuple[str, ...], config_key: str) -> str:
    """Vault, then environment, then config."""
    return vault_secret(label) or env_or_config(env_names, config_key)


def device_label(device: Any) -> str:
    """Where a device's own key lives in the vault. Lefant robots are Tuya devices, and the
    Tuya id is stable, so their key survives a rename of the device."""
    provider = str(getattr(device, "provider", "") or "")
    provider = "tuya" if provider == "lefant" else provider
    return f"home/{provider}/{getattr(device, 'dev_id', '') or getattr(device, 'id', '')}"


def device_secret(device: Any, purpose: str) -> str:
    """A device's own key: the vault, then the environment variable it names."""
    value = vault_secret(device_label(device))
    if value:
        return value
    if str(getattr(device, "token_env", "") or "").strip():
        return require_env(device.token_env, purpose)
    raise NotConfigured(
        f"{purpose} for {getattr(device, 'id', '?')!r} is not stored",
        f"store it: navig vault set vault://{device_label(device)}")


def ha_target() -> tuple[str, str]:
    """Home Assistant base URL and long-lived token (empty strings when unset)."""
    url = env_or_config(("NAVIG_HA_URL", "HA_URL"), "homeassistant.url").rstrip("/")
    token = env_or_config(("NAVIG_HA_TOKEN", "HA_TOKEN"), "homeassistant.token")
    return url, token


def govee_key() -> str:
    return credential("home/govee/api_key", ("NAVIG_GOVEE_API_KEY", "GOVEE_API_KEY"),
                      "govee.api_key")


def tts_entity() -> str:
    return env_or_config(("NAVIG_HA_TTS_ENTITY", "HA_TTS_ENTITY"), "homeassistant.tts_entity")


def notify_service() -> str:
    return env_or_config(("NAVIG_HA_NOTIFY_SERVICE", "HA_NOTIFY_SERVICE"),
                         "homeassistant.notify_service")


def shared_telegram_token() -> str:
    """The bot token as NAVIG core resolves it (vault, then ``.env``, then config).

    Reading only the environment and ``config.yaml`` missed a token kept in the vault, so
    the Telegram fallback reported "not configured" on an install that had one.
    """
    try:
        from navig.messaging.secrets import resolve_telegram_bot_token  # noqa: PLC0415

        return str(resolve_telegram_bot_token() or "").strip()
    except Exception:  # noqa: BLE001 - core missing or vault locked: fall back to config
        return ""


def telegram_target() -> tuple[str, str]:
    token = ""
    for name in ("NAVIG_TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"):
        token = os.environ.get(name, "").strip()
        if token:
            break
    token = token or shared_telegram_token() or config_value("telegram.bot_token").strip()
    chat = env_or_config(("NAVIG_TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_ID"), "telegram.chat_id")
    return token, chat


def masked(value: str) -> str:
    """A credential safe to put on screen: enough to tell two keys apart, never enough to use."""
    if not value:
        return "(none)"
    if len(value) <= 12:
        return "****"
    return f"{value[:4]}…{value[-4:]}"


def require_env(variable: str, purpose: str) -> str:
    """Resolve a credential the inventory stores *by name*."""
    name = (variable or "").strip()
    if not name:
        raise NotConfigured(
            f"{purpose} needs an environment variable, but the device names none",
            "add it with `navig home add ... --token-env <VARIABLE_NAME>`, "
            "then set that variable in your shell",
        )
    value = os.environ.get(name, "").strip()
    if not value:
        raise NotConfigured(
            f"the environment variable {name} is not set — it holds {purpose}",
            f'set it for this shell: $env:{name} = "..." (PowerShell) '
            f'or export {name}="..." (bash)',
        )
    return value


# ── optional dependencies ────────────────────────────────────────────────


def installed(module: str) -> bool:
    import importlib.util  # noqa: PLC0415 - tiny, and keeps import cost local

    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):  # pragma: no cover - defensive
        return False


def import_optional(module: str, *, extra: str, package: str, purpose: str) -> Any:
    """Import an optional provider library or explain exactly how to install it."""
    try:
        return __import__(module)
    except ImportError as exc:
        raise NotConfigured(
            f"{purpose} needs the optional {package} package ({module} is not installed)",
            f'install it with: pip install "navig-home[{extra}]"',
        ) from exc


# ── HTTP ─────────────────────────────────────────────────────────────────


def _http_detail(exc: urllib.error.HTTPError) -> str:
    try:
        return exc.read().decode("utf-8", "replace")[:200]
    except (OSError, ValueError):  # pragma: no cover - defensive
        return ""


def http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 10.0,
    service: str = "the provider",
    hint: str = "",
    expose_url: bool = True,
) -> Any:
    """One JSON request with the error classes a smart-home API actually produces."""
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    request_headers = {"Accept": "application/json"}
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=payload, method=method.upper(),
                                     headers=request_headers)
    where = f" at {url}" if expose_url else ""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = _http_detail(exc)
        if exc.code in (401, 403):
            raise ProviderError(
                f"{service} rejected the credential (HTTP {exc.code})",
                hint or "check the token / API key this provider uses",
            ) from exc
        if exc.code == 404:
            raise ProviderError(
                f"{service} returned 404 for this target{where}",
                "check the entity id / device id in the inventory",
            ) from exc
        if exc.code == 429:
            raise ProviderError(f"{service} is rate-limiting requests (HTTP 429)",
                                "wait a minute and retry") from exc
        raise ProviderError(f"{service} error {exc.code}{where}: {detail}",
                            hint) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise ProviderError(
            f"could not reach {service}{where}: {str(exc)[:160]}",
            hint or "check the address, the network, and that the service is running",
        ) from exc
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ProviderError(f"{service} returned something that is not JSON",
                            hint) from exc


# ── colours (shared by every provider that accepts one) ─────────────────


def parse_hex_color(value: str) -> tuple[int, int, int]:
    text = str(value or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        raise ValueError(f"not a colour: {value!r}")
    try:
        return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    except ValueError as exc:
        raise ValueError(f"not a colour: {value!r}") from exc
