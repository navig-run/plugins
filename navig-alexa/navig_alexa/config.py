"""navig-alexa settings — NAVIG's config when it is installed, environment when it is not.

Everything is resolved through :mod:`navig_sdk`, so the plugin reads the same
``~/.navig/config.yaml`` NAVIG writes (``alexa.skill_id``, ``alexa.invocation_name``,
``homeassistant.url`` …) without importing navig itself.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"})


def _env(*names: str) -> str:
    """First non-empty environment value among *names* (a test/dev override)."""
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def _config(key: str, default: str = "") -> str:
    """A dotted NAVIG config value, or *default* when navig/navig-sdk cannot answer."""
    try:
        from navig_sdk import settings  # noqa: PLC0415 - lazy, keeps --version fast
    except ImportError:  # pragma: no cover - navig-sdk is a declared dependency
        return default
    try:
        value: Any = settings.get_path(key, default)
    except Exception:  # noqa: BLE001 - a broken config must not break the skill
        return default
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def is_loopback_host(host: str) -> bool:
    """True for addresses that cannot be reached from outside this machine."""
    return host.strip().lower() in LOOPBACK_HOSTS


@dataclass(frozen=True)
class Settings:
    """Resolved skill settings. Construct directly in tests; :meth:`load` for real runs."""

    skill_id: str = ""
    invocation_name: str = "navig"
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    navig_bin: str = "navig"
    # Alexa gives a custom skill ~8 s to answer; leave margin for the round trip.
    timeout: float = 6.0
    amazon_domain: str = "amazon.com"
    ha_url: str = ""
    ha_token: str = ""
    ha_notify_service: str = "notify.notify"

    @classmethod
    def load(cls) -> "Settings":
        """Read NAVIG config (and ``NAVIG_ALEXA_*`` / ``HA_*`` environment overrides)."""
        port_text = _env("NAVIG_ALEXA_PORT") or _config("alexa.server.port", str(DEFAULT_PORT))
        try:
            port = int(str(port_text).strip())
        except ValueError:
            port = DEFAULT_PORT
        return cls(
            skill_id=_env("NAVIG_ALEXA_SKILL_ID") or _config("alexa.skill_id", ""),
            invocation_name=_env("NAVIG_ALEXA_INVOCATION")
            or _config("alexa.invocation_name", "navig"),
            host=_config("alexa.server.host", DEFAULT_HOST),
            port=port,
            navig_bin=_config("alexa.navig_bin", "navig"),
            amazon_domain=_env("NAVIG_ALEXA_DOMAIN")
            or _config("alexa.amazon_domain", "amazon.com"),
            ha_url=(_env("HA_URL") or _config("homeassistant.url", "")).rstrip("/"),
            ha_token=_env("HA_TOKEN") or _config("homeassistant.token", ""),
            ha_notify_service=_config("alexa.ha_notify_service", "notify.notify"),
        )

    def masked_skill_id(self) -> str:
        """The skill id for display — enough to recognise, not the full value."""
        if not self.skill_id:
            return ""
        if len(self.skill_id) <= 14:
            return self.skill_id[:6] + "…"
        return f"{self.skill_id[:14]}…{self.skill_id[-4:]}"

    def public_dict(self) -> dict[str, Any]:
        """Settings safe to print in ``--json`` / status output (no token, no full id)."""
        return {
            "skill_id": self.masked_skill_id(),
            "skill_id_configured": bool(self.skill_id),
            "invocation_name": self.invocation_name,
            "host": self.host,
            "port": self.port,
            "amazon_domain": self.amazon_domain,
            "home_assistant_configured": bool(self.ha_url and self.ha_token),
        }
