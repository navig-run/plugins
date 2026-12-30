"""Per-space, per-mailbox watch state — plus the cross-mailbox duplicate guard.

``history_id`` is the cursor for incremental sync; ``seen_ids`` (capped) is the belt-and-braces
guard against acting twice on one message when the cursor has to be rebuilt from a time-window
search; ``seeded`` records that the first run has happened (it never notifies the backlog).

With several mailboxes, each one keeps **its own** state file (``state-<address>.json``), because
a cursor is per mailbox. And because the owner forwards everything to every box, one physical
message arrives several times: :func:`claim_message` records its ``Message-ID`` across accounts
so the second, third and fourth copies are skipped instead of notifying the same mail four times.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

from navig_sdk.files import atomic_write_json, load_json_safe

from .space import MailroomPaths

SEEN_CAP = 500
MESSAGE_CAP = 4000
_MESSAGES_FILE = "seen_messages.json"

_DEFAULT: dict[str, Any] = {
    "account": "",
    "history_id": "",
    "seen_ids": [],
    "seeded": False,
    "last_watch": "",
    "last_error": "",
    "label_ids": {},  # label name → id cache, refreshed when a name is missing
}


def state_file(paths: MailroomPaths, account: str = "") -> Any:
    """Per-mailbox state path; the unnamed one keeps the legacy ``state.json``."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(account or "").lower()).strip("-")
    return paths.state_dir / (f"state-{slug}.json" if slug else "state.json")


def load(paths: MailroomPaths, account: str = "") -> dict[str, Any]:
    data = load_json_safe(state_file(paths, account), default=_DEFAULT)
    out = dict(_DEFAULT)
    if isinstance(data, dict):
        out.update({k: data.get(k, out[k]) for k in out})
    out["seen_ids"] = list(out.get("seen_ids") or [])[:SEEN_CAP]
    out["label_ids"] = dict(out.get("label_ids") or {})
    return out


def save(paths: MailroomPaths, state: dict[str, Any], account: str = "") -> None:
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    state = dict(state)
    state["seen_ids"] = list(state.get("seen_ids") or [])[:SEEN_CAP]
    atomic_write_json(state, state_file(paths, account))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def remember(state: dict[str, Any], ids: list[str]) -> None:
    seen = [i for i in ids if i] + [
        i for i in state.get("seen_ids") or [] if i not in set(ids)
    ]
    state["seen_ids"] = seen[:SEEN_CAP]


# ── cross-mailbox duplicates ───────────────────────────────────────────────


def _message_key(message_id: str) -> str:
    return hashlib.sha256(str(message_id).strip().lower().encode("utf-8")).hexdigest()[:32]


def _messages_path(paths: MailroomPaths) -> Any:
    return paths.state_dir / _MESSAGES_FILE


def seen_message(paths: MailroomPaths, message_id: str) -> bool:
    """True when this ``Message-ID`` was already processed successfully. Changes nothing."""
    if not message_id:
        return False
    data = load_json_safe(_messages_path(paths), default={})
    return _message_key(message_id) in ((data or {}).get("ids") or [] if isinstance(data, dict) else [])


def claim_message(paths: MailroomPaths, message_id: str) -> bool:
    """True the first time this ``Message-ID`` is processed, False for forwarded copies.

    A message without a ``Message-ID`` is always its own claim (nothing to compare).
    """
    if not message_id:
        return True
    path = _messages_path(paths)
    data = load_json_safe(path, default={})
    seen = list((data or {}).get("ids") or []) if isinstance(data, dict) else []
    key = _message_key(message_id)
    if key in seen:
        return False
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json({"ids": [key, *seen][:MESSAGE_CAP]}, path)
    return True


def reset_messages(paths: MailroomPaths) -> None:
    """Forget the duplicate guard (used by tests and by ``watch --reseed``)."""
    try:
        _messages_path(paths).unlink(missing_ok=True)
    except OSError:
        pass
