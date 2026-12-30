"""navig-alice settings — NAVIG's config when installed, environment when it is not.

Everything is resolved through :mod:`navig_sdk`, so the plugin reads the same
``~/.navig/config.yaml`` NAVIG writes (``alice.skill_id``, ``yandex.iot_token``,
``alice.server.port`` …) without importing navig itself.

Two secrets matter here:

* ``yandex.iot_token`` — a Yandex OAuth token with the ``iot:view`` / ``iot:control``
  scopes. It is read from ``YANDEX_IOT_TOKEN`` first, then from NAVIG config. It is
  never printed: every display path goes through :meth:`Settings.masked_token`.
* ``alice.webhook_secret`` — an *optional* shared token for deployments behind a
  reverse proxy that can inject a header. Yandex Dialogs itself neither signs
  webhooks nor lets a skill set custom headers, so this is a proxy-level lock, not
  a Yandex feature; the real lock is ``alice.skill_id`` pinning (see README).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8791
#: Yandex Dialogs aborts the session after 4.5 s, so dispatch gets less than that.
DEFAULT_TIMEOUT = 3.5
#: Documented host for the "API for user applications" (smart-home client API).
DEFAULT_IOT_BASE_URL = "https://api.iot.yandex.net/v1.0"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"})
INSTALL_HINT = "pip install ./plugins/navig-home"

#: Keys NAVIG config may carry the smart-home token under (checked in order).
_IOT_TOKEN_CONFIG_KEYS = ("yandex.iot_token",)
_SKILL_ID_CONFIG_KEYS = ("alice.skill_id",)


def _env(*names: str) -> str:
    """First non-empty environment value among *names* (a test/dev override)."""
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def _config(*keys: str, default: str = "") -> str:
    """First non-empty dotted NAVIG config value, or *default* when unavailable."""
    try:
        from navig_sdk import settings  # noqa: PLC0415 - lazy, keeps --version fast
    except ImportError:  # pragma: no cover - navig-sdk is a declared dependency
        return default
    for key in keys:
        try:
            value: Any = settings.get_path(key, None)
        except Exception:  # noqa: BLE001 - a broken config must not break the skill
            continue
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return default


def _config_bool(key: str, default: bool = False) -> bool:
    """A dotted boolean config value, coerced the way NAVIG stores toggles."""
    text = _config(key, default="")
    if not text:
        return default
    try:
        from navig_sdk.host import coerce_bool  # noqa: PLC0415 - lazy
    except ImportError:  # pragma: no cover
        return text.strip().lower() in {"1", "true", "yes", "on"}
    return bool(coerce_bool(text, default))


def is_loopback_host(host: str) -> bool:
    """True for addresses that cannot be reached from outside this machine."""
    return host.strip().lower() in LOOPBACK_HOSTS


def mask_secret(value: str, *, keep_start: int = 6, keep_end: int = 4) -> str:
    """A recognisable but useless form of a secret — enough to tell it is set."""
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) <= keep_start + keep_end:
        return "••••"
    return f"{text[:keep_start]}…{text[-keep_end:]}"


def _float(value: str, default: float, *, minimum: float, maximum: float) -> float:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    return min(max(number, minimum), maximum)


@dataclass(frozen=True)
class Settings:
    """Resolved settings. Construct directly in tests; :meth:`load` for real runs."""

    skill_id: str = ""
    webhook_secret: str = ""
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    navig_bin: str = "navig"
    timeout: float = DEFAULT_TIMEOUT
    iot_token: str = ""
    iot_base_url: str = DEFAULT_IOT_BASE_URL
    store_user_state: bool = False

    @classmethod
    def load(cls) -> "Settings":
        """Read NAVIG config (and the ``NAVIG_ALICE_*`` / ``YANDEX_IOT_TOKEN`` overrides)."""
        port_text = _env("NAVIG_ALICE_PORT") or _config("alice.server.port", default="")
        try:
            port = int(str(port_text).strip())
        except (TypeError, ValueError):
            port = DEFAULT_PORT
        if not 0 < port < 65536:
            port = DEFAULT_PORT
        timeout = _float(
            _env("NAVIG_ALICE_TIMEOUT") or _config("alice.timeout", default=""),
            DEFAULT_TIMEOUT,
            minimum=0.5,
            maximum=4.0,
        )
        return cls(
            skill_id=_env("NAVIG_ALICE_SKILL_ID") or _config(*_SKILL_ID_CONFIG_KEYS),
            webhook_secret=_env("NAVIG_ALICE_WEBHOOK_SECRET")
            or _config("alice.webhook_secret"),
            host=_config("alice.server.host", default=DEFAULT_HOST),
            port=port,
            navig_bin=_config("alice.navig_bin", default="navig"),
            timeout=timeout,
            iot_token=_env("YANDEX_IOT_TOKEN") or _config(*_IOT_TOKEN_CONFIG_KEYS),
            iot_base_url=_config(
                "yandex.iot_base_url", "alice.iot_base_url", default=DEFAULT_IOT_BASE_URL
            ).rstrip("/"),
            store_user_state=_config_bool("alice.store_user_state", False),
        )

    def masked_skill_id(self) -> str:
        """The skill id for display — enough to recognise, not the full value."""
        if not self.skill_id:
            return ""
        if len(self.skill_id) <= 14:
            return self.skill_id[:6] + "…"
        return f"{self.skill_id[:8]}…{self.skill_id[-4:]}"

    def masked_token(self) -> str:
        """The smart-home token for display — first/last characters only."""
        return mask_secret(self.iot_token)

    @property
    def iot_configured(self) -> bool:
        return bool(self.iot_token)

    def public_dict(self) -> dict[str, Any]:
        """Settings safe to print in ``--json`` / status output (no token, no full id)."""
        return {
            "skill_id": self.masked_skill_id(),
            "skill_id_configured": bool(self.skill_id),
            "webhook_secret_configured": bool(self.webhook_secret),
            "host": self.host,
            "port": self.port,
            "timeout_s": self.timeout,
            "iot_token": self.masked_token(),
            "iot_token_configured": self.iot_configured,
            "iot_base_url": self.iot_base_url,
            "store_user_state": self.store_user_state,
        }
