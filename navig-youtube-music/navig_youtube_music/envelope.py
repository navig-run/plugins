"""The stable ``--json`` envelope (schema_version 1.0) and redaction.

One envelope for every command, so an agent parses one shape instead of N:

    {
      "schema_version": "1.0",
      "request_id": "<uuid4>",
      "app": "youtube-music",
      "action": "play",
      "ok": true,
      "timestamp": "2026-10-20T18:30:00.000Z",
      "selected_transport": "native-api",
      "data": {...},                 # action payload (typed records)
      "error": null,                 # {"code", "category", "message", "hint", ...}
      "verification": {...},         # observed postcondition evidence, when relevant
      "warnings": [],
      "meta": {"plugin_version", "duration_ms", "app_version", "schema_version"}
    }

``navig music status --json`` and the MCP tools both emit this; the MCP handlers return the
``data``+``error`` part so a model does not pay for envelope boilerplate twice.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import APP_ID, SCHEMA_VERSION, __version__

#: Keys whose values never leave the process. Kept narrow on purpose: ``key`` alone is too
#: broad (it would redact every ``"keys"`` field), so only credential-shaped names match.
_SECRET_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "api_token",
        "auth_token",
        "authorization",
        "password",
        "secret",
        "client_secret",
        "cookie",
        "cookies",
        "set-cookie",
        "x-api-key",
        "vault_value",
    }
)

#: Substrings that make a value a secret regardless of its key (bearer tokens, cookies).
_SECRET_MARKERS = ("bearer ", "sessionid=", "sapisid=", "hsid=", "ssid=")


def utc_now_iso() -> str:
    """RFC 3339 UTC with milliseconds — stable across platforms and JSON-safe."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"
    )


def new_request_id() -> str:
    return uuid.uuid4().hex


def redact(value: Any, *, _depth: int = 0) -> Any:
    """Recursively strip credential-shaped keys and values before logging/exporting.

    A token in a diagnostic is a credential leak in a bug report. Redaction runs on the way
    OUT (envelope, export, logs) — it is not a substitute for not keeping secrets in state.
    """
    if _depth > 12:
        return "[depth-limit]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).strip().lower()
            if lowered in _SECRET_KEYS or lowered.endswith(("_token", "_secret", "_password")):
                out[str(key)] = "[redacted]"
            else:
                out[str(key)] = redact(item, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        lowered = value.strip().lower()
        if any(marker in lowered for marker in _SECRET_MARKERS):
            return "[redacted]"
        return value
    return value


@dataclass
class Envelope:
    """One command result. Build it with :func:`ok` or :func:`fail`."""

    action: str
    ok: bool
    data: Any = None
    error: dict[str, Any] | None = None
    selected_transport: str = ""
    verification: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    request_id: str = field(default_factory=new_request_id)
    timestamp: str = field(default_factory=utc_now_iso)
    duration_ms: int = 0
    app_version: str = ""
    plugin_version: str = __version__

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "request_id": self.request_id,
            "app": APP_ID,
            "action": self.action,
            "ok": bool(self.ok),
            "timestamp": self.timestamp,
            "selected_transport": self.selected_transport,
            "data": self.data,
            "error": self.error,
            "verification": self.verification,
            "warnings": list(self.warnings),
            "meta": {
                "plugin_version": self.plugin_version,
                "app_version": self.app_version,
                "schema_version": SCHEMA_VERSION,
                "duration_ms": int(self.duration_ms),
            },
        }
        return redact(payload)


def ok(
    action: str,
    data: Any = None,
    *,
    transport: str = "",
    verification: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    started: float | None = None,
    request_id: str = "",
) -> dict[str, Any]:
    env = Envelope(
        action=action,
        ok=True,
        data=data,
        selected_transport=transport,
        verification=verification,
        warnings=list(warnings or []),
        request_id=request_id or new_request_id(),
        duration_ms=_elapsed_ms(started),
    )
    return env.as_dict()


def fail(
    action: str,
    error: Any,
    *,
    transport: str = "",
    verification: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
    started: float | None = None,
    request_id: str = "",
) -> dict[str, Any]:
    from .errors import MusicError  # local import: envelope must not import the CLI

    payload = error.as_dict() if isinstance(error, MusicError) else {
        "code": "INTERNAL_ERROR",
        "category": "operation",
        "message": str(error),
        "hint": "",
        "retryable": False,
        "details": {},
    }
    env = Envelope(
        action=action,
        ok=False,
        data=None,
        error=payload,
        selected_transport=transport,
        verification=verification,
        warnings=list(warnings or []),
        request_id=request_id or new_request_id(),
        duration_ms=_elapsed_ms(started),
    )
    return env.as_dict()


def _elapsed_ms(started: float | None) -> int:
    if not started:
        return 0
    return int(max(0.0, (time.monotonic() - started) * 1000))
