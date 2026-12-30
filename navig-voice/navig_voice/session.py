"""Two-tier memory, tier one: the small per-session state.

The session is turn-glue, not history: the active skill, the slot a follow-up
question is waiting for, and the last device (so "turn it off" has a referent).
It lives in memory (one server process, one CLI process) and is never written to
disk; the durable tier is :mod:`navig_voice.profile` and is written only by an
explicit intent.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

#: How many pending slots a session may carry before the oldest is dropped.
MAX_PENDING_SLOTS = 8

#: A follow-up belongs to the conversation for this long, then it starts fresh.
FOLLOW_UP_SECONDS = 300.0
MAX_HISTORY = 6

#: Words that refer back to the last device ("turn it off").
REFERRING_WORDS = frozenset(
    {"it", "that", "this", "them", "ce", "cet", "cette", "ca", "ça", "это", "его", "её", "их"}
)


@dataclass
class SessionState:
    """Small (< a few KB) per-session dialog state."""

    turns: int = 0
    active_skill: str = ""
    pending_intent: str = ""
    pending_slot: str = ""
    pending_language: str = ""
    pending_slots: dict[str, Any] = field(default_factory=dict)
    last_device: str = ""
    last_intent: str = ""
    #: Set by "answer in French"; empty means: answer in the language that was spoken.
    reply_language: str = ""
    history: list[tuple[float, str, str]] = field(default_factory=list)
    pending_since: float = 0.0

    def remember(self, said: str, answered: str) -> None:
        """Keep one exchange for a follow-up question. In memory only."""
        self.history = [*self.history[-(MAX_HISTORY - 1):], (time.monotonic(), said, answered)]

    def recent_history(self) -> list[dict[str, str]]:
        """The conversation so far, unless it has gone quiet."""
        if self.history and time.monotonic() - self.history[-1][0] > FOLLOW_UP_SECONDS:
            self.history = []
        return [{"role": role, "content": text} for _at, said, answered in self.history
                for role, text in (("user", said), ("assistant", answered))]

    def set_pending(
        self,
        *,
        intent: str,
        slot: str,
        slots: dict[str, Any],
        language: str,
        skill: str = "",
    ) -> None:
        self.pending_intent = intent
        self.pending_slot = slot
        self.pending_language = language
        self.pending_slots = dict(slots)
        self.active_skill = skill or self.active_skill
        self.pending_since = time.monotonic()

    def clear_pending(self) -> None:
        self.pending_intent = ""
        self.pending_slot = ""
        self.pending_language = ""
        self.pending_slots = {}

    @property
    def waiting(self) -> bool:
        # An unanswered question must not swallow what someone says ten minutes later.
        fresh = time.monotonic() - self.pending_since <= FOLLOW_UP_SECONDS
        return bool(self.pending_intent and self.pending_slot and fresh)

    def resolve_reference(self, device: str) -> str:
        """Replace "it"/"that" with the last device when there is one."""
        text = str(device or "").strip()
        if text.casefold() in REFERRING_WORDS and self.last_device:
            return self.last_device
        return text

    def record(self, intent: str, skill: str, *, device: str = "") -> None:
        self.turns += 1
        self.last_intent = intent
        self.active_skill = skill or self.active_skill
        if device:
            self.last_device = device

    def as_dict(self) -> dict[str, Any]:
        return {
            "turns": self.turns,
            "active_skill": self.active_skill,
            "pending_intent": self.pending_intent,
            "pending_slot": self.pending_slot,
            "pending_slots": dict(self.pending_slots),
            "last_device": self.last_device,
            "last_intent": self.last_intent,
        }
