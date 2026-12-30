"""Typed errors — every failure is machine-readable, actionable and never silent.

The CLI prints ``str(exc)`` and ``exc.hint``; ``--json`` serialises :meth:`MusicError.as_dict`.
A code is part of the plugin's contract: tests pin the codes, agents switch on them, and a
code never changes meaning without a ``SCHEMA_VERSION`` bump.

Two rules this module exists to hold:

* **No silent fallback.** When the native API cannot do something, the error says which
  transport was tried and what would be needed — it never quietly runs an unrelated action
  (a "queue remove" that instead clears the queue is data loss, not a fallback).
* **Verification failure is a failure.** If an action was dispatched but the resulting state
  does not match what was asked, the call raises ``VERIFICATION_FAILED`` — a click event or a
  200 response is not proof.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ── the code registry (append-only within a schema major) ─────────────────────────────────
APP_NOT_FOUND = "APP_NOT_FOUND"
APP_NOT_RUNNING = "APP_NOT_RUNNING"
APP_UNRESPONSIVE = "APP_UNRESPONSIVE"
APP_RESTARTED = "APP_RESTARTED"
API_DISABLED = "API_DISABLED"
API_UNREACHABLE = "API_UNREACHABLE"
API_UNAUTHENTICATED = "API_UNAUTHENTICATED"
API_FORBIDDEN = "API_FORBIDDEN"
AUTH_DENIED = "AUTH_DENIED"
AUTH_TIMEOUT = "AUTH_TIMEOUT"
AUTH_REQUIRED = "AUTH_REQUIRED"
VAULT_UNAVAILABLE = "VAULT_UNAVAILABLE"
CDP_UNAVAILABLE = "CDP_UNAVAILABLE"
CDP_NOT_VERIFIED = "CDP_NOT_VERIFIED"
CDP_PAGE_NOT_FOUND = "CDP_PAGE_NOT_FOUND"
CDP_PROTOCOL_ERROR = "CDP_PROTOCOL_ERROR"
PORT_COLLISION = "PORT_COLLISION"
NOT_LOGGED_IN = "NOT_LOGGED_IN"
NO_ACTIVE_TRACK = "NO_ACTIVE_TRACK"
INVALID_INPUT = "INVALID_INPUT"
UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
TRANSPORT_UNAVAILABLE = "TRANSPORT_UNAVAILABLE"
AMBIGUOUS_QUERY = "AMBIGUOUS_QUERY"
NO_MATCH = "NO_MATCH"
PLAYBACK_NOT_STARTED = "PLAYBACK_NOT_STARTED"
VERIFICATION_FAILED = "VERIFICATION_FAILED"
USER_INTERFERENCE = "USER_INTERFERENCE"
QUEUE_CONTEXT_MISSING = "QUEUE_CONTEXT_MISSING"
DESTRUCTIVE_CONFIRMATION_REQUIRED = "DESTRUCTIVE_CONFIRMATION_REQUIRED"
PERMISSION_DENIED = "PERMISSION_DENIED"
RATE_LIMITED = "RATE_LIMITED"
TIMEOUT = "TIMEOUT"
CONNECTION_LOST = "CONNECTION_LOST"
EXPORT_FAILED = "EXPORT_FAILED"
ENGINE_MISSING = "ENGINE_MISSING"
FFMPEG_MISSING = "FFMPEG_MISSING"
DOWNLOAD_FAILED = "DOWNLOAD_FAILED"
DOWNLOAD_WRITE_FAILED = "DOWNLOAD_WRITE_FAILED"
FILE_NOT_FOUND = "FILE_NOT_FOUND"
FILE_UNSUPPORTED = "FILE_UNSUPPORTED"
UPLOAD_UNAVAILABLE = "UPLOAD_UNAVAILABLE"
UPLOAD_REFUSED = "UPLOAD_REFUSED"
UPLOAD_FAILED = "UPLOAD_FAILED"
IMPORT_FAILED = "IMPORT_FAILED"
UI_CONTROL_NOT_FOUND = "UI_CONTROL_NOT_FOUND"
INTERNAL_ERROR = "INTERNAL_ERROR"

#: Category → exit-code class for the CLI (usage=2, operation=1).
CATEGORIES: dict[str, str] = {
    APP_NOT_FOUND: "environment",
    APP_NOT_RUNNING: "environment",
    APP_UNRESPONSIVE: "environment",
    APP_RESTARTED: "environment",
    API_DISABLED: "transport",
    API_UNREACHABLE: "transport",
    API_UNAUTHENTICATED: "auth",
    API_FORBIDDEN: "auth",
    AUTH_DENIED: "auth",
    AUTH_TIMEOUT: "auth",
    AUTH_REQUIRED: "auth",
    VAULT_UNAVAILABLE: "environment",
    CDP_UNAVAILABLE: "transport",
    CDP_NOT_VERIFIED: "transport",
    CDP_PAGE_NOT_FOUND: "transport",
    CDP_PROTOCOL_ERROR: "transport",
    PORT_COLLISION: "transport",
    NOT_LOGGED_IN: "app-state",
    NO_ACTIVE_TRACK: "app-state",
    INVALID_INPUT: "usage",
    UNSUPPORTED_CAPABILITY: "capability",
    TRANSPORT_UNAVAILABLE: "transport",
    AMBIGUOUS_QUERY: "resolution",
    NO_MATCH: "resolution",
    PLAYBACK_NOT_STARTED: "app-state",
    VERIFICATION_FAILED: "verification",
    USER_INTERFERENCE: "verification",
    QUEUE_CONTEXT_MISSING: "app-state",
    DESTRUCTIVE_CONFIRMATION_REQUIRED: "usage",
    PERMISSION_DENIED: "capability",
    RATE_LIMITED: "transport",
    TIMEOUT: "transport",
    CONNECTION_LOST: "transport",
    EXPORT_FAILED: "operation",
    ENGINE_MISSING: "environment",
    FFMPEG_MISSING: "environment",
    DOWNLOAD_FAILED: "operation",
    DOWNLOAD_WRITE_FAILED: "operation",
    FILE_NOT_FOUND: "usage",
    FILE_UNSUPPORTED: "usage",
    UPLOAD_UNAVAILABLE: "capability",
    UPLOAD_REFUSED: "capability",
    UPLOAD_FAILED: "operation",
    IMPORT_FAILED: "operation",
    UI_CONTROL_NOT_FOUND: "capability",
    INTERNAL_ERROR: "operation",
}

#: Codes that retrying the *read* may fix. Mutations are never blindly retried.
RETRYABLE = frozenset({RATE_LIMITED, TIMEOUT, CONNECTION_LOST, API_UNREACHABLE})


@dataclass
class MusicError(Exception):
    """A typed, actionable failure.

    ``code`` is stable; ``message`` is one line for a human; ``hint`` is the next action;
    ``details`` carries machine-readable evidence (candidates, observed state, transport).
    """

    code: str
    message: str
    hint: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    retryable: bool = False

    def __post_init__(self) -> None:
        Exception.__init__(self, self.message)
        if self.code not in CATEGORIES:
            # A typo here would silently become INTERNAL_ERROR for every caller. Fail loudly
            # in tests instead; at runtime keep the message but mark it unknown.
            self.code = INTERNAL_ERROR
            self.details.setdefault("original_code", str(self.code))
        if self.code in RETRYABLE:
            self.retryable = True

    @property
    def category(self) -> str:
        return CATEGORIES.get(self.code, "operation")

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "category": self.category,
            "message": self.message,
            "hint": self.hint,
            "retryable": bool(self.retryable),
            "details": self.details or {},
        }

    def __str__(self) -> str:
        return f"{self.code}: {self.message}" if self.code else self.message


def unsupported(capability: str, reason: str, *, evidence: str = "") -> MusicError:
    """The app (not NAVIG) does not expose this action — say so, never substitute."""
    return MusicError(
        UNSUPPORTED_CAPABILITY,
        f"the installed YouTube Music desktop app does not expose '{capability}'",
        reason,
        {"capability": capability, "evidence": evidence},
    )
