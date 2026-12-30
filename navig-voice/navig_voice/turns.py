"""The turn journal: one spoken turn has one effect, whatever the network does.

A turn id is made once, when the person stops speaking. The journal notes that the turn
started *before* anything happens and keeps the reply once it has. A repeat of the id then:

* returns the stored reply when the turn finished;
* runs a note again when it did not — the capture id is derived from the turn id, so
  NAVIG's inbox writes one note however often it is asked;
* refuses anything else, because "did OBS start?" cannot be answered by starting it again.
"""

from __future__ import annotations

import re
import time
from typing import Any

from navig_voice import paths
from navig_voice.locking import FileLock
from navig_voice.store import read_json, write_json

KEEP_TURNS = 200
KEEP_SECONDS = 24 * 3600
OUTBOX_LIMIT = 100

_TURN_RE = re.compile(r"^[A-Za-z0-9_-]{8,56}$")


def valid_turn_id(turn_id: str) -> bool:
    return bool(_TURN_RE.match(turn_id))


def capture_id(turn_id: str) -> str:
    return f"voice-{turn_id}"


class _JsonFile:
    name = ""

    def __init__(self) -> None:
        self.path = paths.voice_dir() / self.name

    def _lock(self) -> FileLock:
        return FileLock(self.path.with_suffix(".lock"))


class TurnJournal(_JsonFile):
    name = "turns.json"

    def lookup(self, turn_id: str) -> dict[str, Any] | None:
        entry = (read_json(self.path).get("turns") or {}).get(turn_id)
        return entry if isinstance(entry, dict) else None

    def start(self, turn_id: str, intent: str, device: str = "") -> None:
        self._put(turn_id, {"state": "started", "intent": intent, "device": device, "at": time.time()})

    def finish(self, turn_id: str, intent: str, reply: dict[str, Any], device: str = "") -> None:
        self._put(turn_id, {"state": "done", "intent": intent, "device": device,
                            "at": time.time(), "reply": reply})

    def _put(self, turn_id: str, entry: dict[str, Any]) -> None:
        with self._lock():
            turns = dict(read_json(self.path).get("turns") or {})
            turns.pop(turn_id, None)
            turns[turn_id] = entry
            oldest = time.time() - KEEP_SECONDS
            kept = [(k, v) for k, v in turns.items() if float(v.get("at") or 0) >= oldest]
            write_json(self.path, {"version": 1, "turns": dict(kept[-KEEP_TURNS:])})

    def last_note(self, device: str) -> str:
        """The capture id of the newest note this speaker saved, for "undo that note"."""
        for turn_id, entry in reversed(list((read_json(self.path).get("turns") or {}).items())):
            data = (entry.get("reply") or {}).get("data") or {}
            if entry.get("device", "") == device and data.get("note_id") and data.get("saved"):
                return str(data["note_id"])
        return ""


class Outbox(_JsonFile):
    """Notes that could not be saved yet. Only notes wait here — never an action."""

    name = "outbox.json"

    def items(self) -> list[dict[str, Any]]:
        items = read_json(self.path).get("notes")
        return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []

    def add(self, note: dict[str, Any]) -> bool:
        with self._lock():
            items = [i for i in self.items() if i.get("id") != note["id"]]
            if len(items) >= OUTBOX_LIMIT:
                return False
            write_json(self.path, {"version": 1, "notes": [*items, note]})
        return True

    def discard(self, note_id: str) -> None:
        with self._lock():
            items = self.items()
            left = [i for i in items if i.get("id") != note_id]
            if len(left) != len(items):
                write_json(self.path, {"version": 1, "notes": left})


__all__ = ["Outbox", "TurnJournal", "capture_id", "valid_turn_id"]
