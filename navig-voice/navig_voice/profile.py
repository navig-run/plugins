"""Two-tier memory, tier two: the durable profile.

``~/.navig/voice/profile.json`` holds what the owner asked NAVIG to remember
("call me Alex"). It is **written only by an explicit intent** (``call me …``,
``appelle-moi …``, ``зови меня …``) — never as a side effect of a normal turn,
the same rule as Alice's memento service: a durable write is a directive the user
asked for, not something a conversation accumulates.

A corrupt profile is reported, never silently replaced: the file is read-only
until the user fixes or deletes it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from navig_voice import paths
from navig_voice.store import read_json, write_json

PROFILE_VERSION = 1
MAX_NAME_CHARS = 40


@dataclass(frozen=True)
class Profile:
    """The durable, explicitly-written preferences."""

    name: str = ""
    room: str = ""
    language: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "room": self.room, "language": self.language}


class ProfileStore:
    """Reads and (only on an explicit intent) writes ``profile.json``."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or paths.profile_path()

    def load(self) -> Profile:
        payload = read_json(self.path)
        if payload.get("version", PROFILE_VERSION) != PROFILE_VERSION:
            from navig_voice.store import StateError

            raise StateError(f"{self.path} has an unsupported profile version")
        return Profile(
            name=str(payload.get("name") or "").strip(),
            room=str(payload.get("room") or "").strip(),
            language=str(payload.get("language") or "").strip(),
        )

    def save(self, profile: Profile) -> None:
        write_json(
            self.path,
            {"version": PROFILE_VERSION, **profile.as_dict()},
        )

    def set_name(self, name: str) -> Profile:
        """Persist the name the owner explicitly asked to be called."""
        clean = " ".join(str(name or "").split()).strip(" .,!?;:«»\"'")[:MAX_NAME_CHARS]
        if not clean:
            raise ValueError("a name is required")
        current = self.load()
        updated = Profile(name=clean, room=current.room, language=current.language)
        self.save(updated)
        return updated

    def clear(self) -> None:
        """Forget the profile (an explicit `navig assistant profile clear`)."""
        try:
            self.path.unlink()
        except FileNotFoundError:
            return
