"""Redaction for the event log.

The log is meant to be read and pasted into issues. Trigger configs and action
payloads routinely carry a webhook secret or an API key, so every event detail
passes through here before it is stored.
"""

from __future__ import annotations

import re
from typing import Any

_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|token|secret|password|passwd|authorization)"
    r"(\s*[:=]\s*)(['\"]?)([^\s,'\"]+)"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]+")
_KNOWN_KEY = re.compile(r"\b(?:sk-[A-Za-z0-9]{10,}|ghp_[A-Za-z0-9]{10,}|xox[baprs]-[A-Za-z0-9-]+)\b")

_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "token",
        "access_token",
        "refresh_token",
        "secret",
        "password",
        "authorization",
        "api_hash",
        "bot_token",
    }
)


def redact_text(text: str) -> str:
    out = _SECRET_ASSIGNMENT.sub(r"\1\2\3***", str(text or ""))
    out = _BEARER.sub("Bearer ***", out)
    out = _KNOWN_KEY.sub("***", out)
    return out


def redact_mapping(value: Any) -> Any:
    """Deep-copy a JSON-shaped value with secret keys and values blanked."""
    if isinstance(value, dict):
        clean: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).strip().lower() in _SENSITIVE_KEYS:
                clean[key] = "***"
            else:
                clean[key] = redact_mapping(item)
        return clean
    if isinstance(value, list):
        return [redact_mapping(item) for item in value]
    if isinstance(value, tuple):
        return [redact_mapping(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


__all__ = ["redact_mapping", "redact_text"]
