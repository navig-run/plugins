"""Redaction — the router's logs never carry a credential.

Every string that reaches a log line, a stats file or a CLI table goes through
:func:`redact_text`, and every mapping through :func:`redact_mapping`. The
patterns cover the key shapes NAVIG actually stores plus the generic
``Authorization`` / ``api_key`` forms a provider error can echo back.
"""

from __future__ import annotations

import re
from typing import Any

_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-(?:or-|ant-|proj-)?[A-Za-z0-9_\-]{6,}"),
    re.compile(r"\bnvr_[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bnvk_[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]{8,}=*"),
    re.compile(r"(?i)\b(?:x-api-key|api[_-]?key)\b\s*[:=]\s*[\"']?[^\s\"',}]{6,}"),
    re.compile(r"(?i)\"authorization\"\s*:\s*\"[^\"]+\""),
)

_SECRET_KEYS = {
    "authorization",
    "x-api-key",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "token",
    "secret",
    "password",
    "cookie",
    "set-cookie",
}

REDACTED = "***"


def redact_text(value: str | None, *, limit: int = 400) -> str:
    """Return *value* with credential-shaped substrings removed and length capped."""
    if not value:
        return ""
    text = str(value)
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def redact_mapping(value: Any) -> Any:
    """Deep-copy *value*, replacing secret-keyed entries and scrubbing strings."""
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            out[key] = REDACTED if str(key).lower() in _SECRET_KEYS else redact_mapping(item)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_mapping(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    """The safe subset of request/response headers for the log."""
    keep = ("user-agent", "content-type", "x-router-strategy", "anthropic-version")
    lowered = {str(k).lower(): v for k, v in headers.items()}
    return {key: redact_text(lowered.get(key, ""), limit=120) for key in keep if key in lowered}
