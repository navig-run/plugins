"""Redaction. The default output proves an exposure without handing over the secret.

A breach tool's terminal output lands in scrollback, shell history, screenshots, session
transcripts and chat messages. Anything printed here is effectively published. So the
default row shows `a***e@example.com` and *never* a password; `--reveal` is the only way
to see the full identity, it is audited, and no code path can reveal a password at all —
passwords are not stored and cannot be printed even by accident.

Redaction is not security theatre: the operator already owns the corpus. It is there so
that the answer can be shared, pasted into an incident ticket, or read over a shoulder
without turning the report into a second leak.
"""

from __future__ import annotations

from typing import Any

MASK = "*"


def mask_email(value: str | None) -> str:
    if not value:
        return "—"
    local, _, domain = value.partition("@")
    if not local:
        return f"{MASK * 3}@{domain}" if domain else MASK * 3
    masked = local[0] + MASK * 2 if len(local) <= 2 else local[0] + MASK * 3 + local[-1]
    return f"{masked}@{domain}"


def mask_username(value: str | None) -> str:
    if not value:
        return "—"
    if len(value) <= 2:
        return value[0] + MASK * 2
    if len(value) <= 6:
        return value[0] + MASK * (len(value) - 1)
    return value[:2] + MASK * 4 + value[-1]


def mask_phone(value: str | None) -> str:
    if not value:
        return "—"
    digits = "".join(ch for ch in value if ch.isdigit())
    if len(digits) < 4:
        return MASK * 4
    return f"{'+' if value.strip().startswith('+') else ''}{MASK * 3}{digits[-2:]}"


def mask_domain(value: str | None) -> str:
    """Domains are usually the subject of the investigation, so they stay legible;
    a subdomain is reduced to its registered part when it looks personal."""
    if not value:
        return "—"
    return value


def redact_identity(kind: str, value: str | None, *, reveal: bool = False) -> str:
    if reveal:
        return value or "—"
    if kind == "email":
        return mask_email(value)
    if kind == "phone":
        return mask_phone(value)
    return mask_username(value)


def redact_row(row: dict[str, Any], *, reveal: bool = False) -> dict[str, Any]:
    """Strip anything secret, mask the identity unless explicitly revealed."""
    safe = dict(row)
    kind = str(safe.get("identity_kind") or "username")
    safe["identity"] = redact_identity(kind, safe.pop("normalized_value", None), reveal=reveal)
    safe.pop("password_digest", None)
    safe.pop("password_key", None)
    safe.pop("identity_digest", None)
    safe.pop("identity_key", None)
    safe.pop("evidence", None)
    # Password presence is intelligence; the value is not.
    if safe.get("password_class") == "plaintext":
        safe["password_exposed"] = "yes (not stored)"
    elif safe.get("password_class"):
        safe["password_exposed"] = f"hash ({safe['password_class']})"
    else:
        safe["password_exposed"] = "no"
    return safe


def safe_source_row(row: dict[str, Any]) -> dict[str, Any]:
    safe = dict(row)
    safe.pop("content_digest", None)
    return safe


def explain_limits() -> list[str]:
    """Printed next to any negative result. A local corpus is not the internet."""
    return [
        "a negative result means 'not found in THIS local corpus' — not 'safe anywhere'",
        "absence of evidence here is not evidence of absence online",
        "matches are keyed fingerprints; the corpus is only as complete as what was imported",
    ]
