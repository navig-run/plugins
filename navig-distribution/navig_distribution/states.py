"""Publication state machine — ported from SCHEMA's audited transition table.

The states are the ones the operator sees in the journal, not an internal
simplification: a publication is ``PUBLISHED`` only when a public URL exists, and
``SUBMITTING`` is reachable only from an approved (or retryable) state. Keeping
the table data — rather than scattered ``if`` statements — is what lets the UI
explain why a row is where it is, and what makes the transition tests cheap.
"""

from __future__ import annotations

from typing import Any

STATUSES = (
    "PLANNED",
    "DRAFTED",
    "NEEDS_APPROVAL",
    "APPROVED",
    "SCHEDULED",
    "SUBMITTING",
    "SUBMITTED",
    "PENDING_REVIEW",
    "PUBLISHED",
    "REJECTED",
    "BLOCKED",
    "RETRYABLE_ERROR",
    "NEEDS_UPDATE",
    "ARCHIVED",
)

TRANSITIONS: dict[str, tuple[str, ...]] = {
    "PLANNED": ("DRAFTED", "BLOCKED", "ARCHIVED"),
    # DRAFTED → SUBMITTING: the manual-package edge — the operator took the
    # prepared package and is submitting it by hand (`publish record`).
    "DRAFTED": ("NEEDS_APPROVAL", "PLANNED", "BLOCKED", "ARCHIVED", "SUBMITTING"),
    "NEEDS_APPROVAL": ("APPROVED", "DRAFTED", "REJECTED", "BLOCKED", "ARCHIVED"),
    "APPROVED": ("SCHEDULED", "SUBMITTING", "NEEDS_APPROVAL", "BLOCKED", "ARCHIVED"),
    "SCHEDULED": ("SUBMITTING", "APPROVED", "BLOCKED", "ARCHIVED"),
    "SUBMITTING": ("SUBMITTED", "RETRYABLE_ERROR", "BLOCKED", "NEEDS_APPROVAL"),
    "SUBMITTED": ("PENDING_REVIEW", "PUBLISHED", "REJECTED", "RETRYABLE_ERROR", "BLOCKED"),
    "PENDING_REVIEW": ("PUBLISHED", "REJECTED", "RETRYABLE_ERROR", "BLOCKED"),
    "PUBLISHED": ("NEEDS_UPDATE", "ARCHIVED"),
    # NEEDS_UPDATE → PUBLISHED: a re-check confirms the page is live again and
    # the content_hash (the approval's binding) has not changed — no re-approval
    # needed for a restored URL; content edits still invalidate via NEEDS_APPROVAL.
    "NEEDS_UPDATE": ("NEEDS_APPROVAL", "ARCHIVED", "PUBLISHED"),
    "REJECTED": ("ARCHIVED", "NEEDS_APPROVAL"),
    "BLOCKED": ("NEEDS_APPROVAL", "ARCHIVED"),
    "RETRYABLE_ERROR": ("SUBMITTING", "BLOCKED", "NEEDS_APPROVAL", "ARCHIVED"),
    "ARCHIVED": ("PLANNED",),
}

#: Buckets the UI colours rows by.
OPEN_STATES = frozenset({"PLANNED", "DRAFTED", "NEEDS_APPROVAL", "APPROVED", "SCHEDULED", "SUBMITTING"})
LIVE_STATES = frozenset({"SUBMITTED", "PENDING_REVIEW", "PUBLISHED"})
DEAD_STATES = frozenset({"REJECTED", "BLOCKED", "RETRYABLE_ERROR", "ARCHIVED"})


class TransitionError(ValueError):
    """Raised when a caller asks for a transition the machine does not allow."""


def can_transition(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, ())


def assert_transition(current: str, target: str) -> None:
    if current == target:
        return
    if target not in TRANSITIONS:
        raise TransitionError(f"unknown publication status: {target}")
    if not can_transition(current, target):
        raise TransitionError(
            f"cannot move a publication from {current} to {target}; "
            f"allowed: {', '.join(TRANSITIONS.get(current, ())) or 'none'}"
        )


def next_states(current: str) -> list[str]:
    return list(TRANSITIONS.get(current, ()))


def bucket(status: str) -> str:
    if status in OPEN_STATES:
        return "open"
    if status in LIVE_STATES:
        return "live"
    return "dead"


def describe(status: str) -> dict[str, Any]:
    return {"status": status, "bucket": bucket(status), "next": next_states(status)}
