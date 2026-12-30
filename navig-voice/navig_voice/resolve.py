"""Typed slot resolution: a spoken name becomes a canonical id before dispatch.

Alice's grammar normalises ``sys.geo``/``sys.time`` into typed JSON under the
model; this module does the same for NAVIG, at the size NAVIG needs:

* ``device`` → an :class:`Entity` resolved against ``navig home list --json``
  (exact id/name first, then a unique substring; ambiguous stays unresolved),
* ``room`` → an :class:`Entity` resolved the same way,
* ``batch`` scope ("everything", "tous", "все") → the power-capable devices.

Resolution is a *read*: it never changes state, which is what makes it safe to
call from the pure ``plan`` phase. A missing ``navig-home`` degrades to the raw
query instead of failing the turn — the command may still resolve it itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from navig_voice import nlu

#: Phrases that mean "every power-capable device", never a device called "all".
BATCH_WORDS: frozenset[str] = frozenset(
    {
        "everything",
        "all",
        "all devices",
        "all lights",
        "all the lights",
        "the house",
        "the whole house",
        "everything in the house",
        "every light",
        "tous",
        "tout",
        "toutes",
        "tout le monde",
        "toute la maison",
        "toutes les lumieres",
        "tous les appareils",
        "все",
        "всё",
        "весь дом",
        "все приборы",
        "все лампы",
        "всё в доме",
    }
)

POWER_KINDS = frozenset({"light", "switch", "media"})


@dataclass(frozen=True)
class Entity:
    """A resolved device or room."""

    query: str
    id: str = ""
    name: str = ""
    kind: str = ""
    room: str = ""
    provider: str = ""
    matched: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "room": self.room,
            "provider": self.provider,
            "matched": self.matched,
        }

    def label(self) -> str:
        return self.name or self.id or self.query


@dataclass
class SlotResolution:
    """What the NLU slots resolved to for this turn."""

    device: Entity | None = None
    room: Entity | None = None
    batch: bool = False
    devices: tuple[Entity, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "device": self.device.as_dict() if self.device else None,
            "room": self.room.as_dict() if self.room else None,
            "batch": self.batch,
            "devices": [entity.as_dict() for entity in self.devices],
        }


def _entry_entity(entry: dict[str, Any], query: str) -> Entity:
    identifier = str(entry.get("id") or "")
    name = str(entry.get("name") or identifier)
    return Entity(
        query=query,
        id=identifier,
        name=name,
        kind=str(entry.get("kind") or ""),
        room=str(entry.get("room") or ""),
        provider=str(entry.get("provider") or ""),
        matched=True,
    )


class Resolver:
    """Resolves spoken names against the home inventory (cached for a few seconds)."""

    def __init__(
        self,
        home: Any,
        *,
        ttl: float = 30.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.home = home
        self.ttl = float(ttl)
        self._clock = clock
        import time  # noqa: PLC0415 - tiny stdlib helper, kept local

        self._time = time.monotonic
        self._cached: list[dict[str, Any]] | None = None
        self._cached_at = 0.0

    # ── inventory access ─────────────────────────────────────────────────

    def inventory(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        if self.home is None:
            return []
        moment = self._time()
        if (
            not refresh
            and self._cached is not None
            and moment - self._cached_at < self.ttl
        ):
            return self._cached
        entries: list[dict[str, Any]] = []
        try:
            entries = list(self.home.inventory())
        except Exception:  # noqa: BLE001 - a broken inventory is not a broken turn
            entries = []
        self._cached = entries
        self._cached_at = moment
        return entries

    def invalidate(self) -> None:
        self._cached = None
        self._cached_at = 0.0

    # ── resolution ───────────────────────────────────────────────────────

    def device(self, query: str) -> Entity:
        """Resolve a device by exact id/name, then a unique substring."""
        text = str(query or "").strip()
        if not text:
            return Entity(query="")
        entries = self.inventory()
        wanted = text.casefold()
        for entry in entries:
            identifier = str(entry.get("id") or "").casefold()
            name = str(entry.get("name") or "").casefold()
            if wanted in (identifier, name):
                return _entry_entity(entry, text)
        matches = [
            entry
            for entry in entries
            if wanted in str(entry.get("id") or "").casefold()
            or wanted in str(entry.get("name") or "").casefold()
        ]
        if len(matches) == 1:
            return _entry_entity(matches[0], text)
        return Entity(query=text)

    def room(self, query: str) -> Entity:
        """Resolve a room name against the inventory's room values."""
        text = str(query or "").strip()
        if not text:
            return Entity(query="")
        wanted = text.casefold()
        rooms: dict[str, dict[str, Any]] = {}
        for entry in self.inventory():
            room = str(entry.get("room") or "").strip()
            if room and wanted in room.casefold():
                rooms.setdefault(room.casefold(), {"room": room, "id": room})
        if len(rooms) == 1:
            entry = next(iter(rooms.values()))
            return Entity(query=text, id=str(entry["room"]), name=str(entry["room"]),
                          room=str(entry["room"]), matched=True)
        return Entity(query=text)

    def is_batch(self, query: str) -> bool:
        """Is *query* the "everything" scope rather than a device name?"""
        folded = " ".join(nlu.fold(nlu.normalize(query)).split())
        return folded in BATCH_WORDS

    def power_devices(self) -> list[Entity]:
        """Every inventory device that can be switched on/off."""
        entities: list[Entity] = []
        for entry in self.inventory():
            capabilities = {str(item) for item in (entry.get("capabilities") or [])}
            kind = str(entry.get("kind") or "").lower()
            if "power" in capabilities or kind in POWER_KINDS:
                entities.append(_entry_entity(entry, str(entry.get("name") or entry.get("id"))))
        return entities

    def resolve(self, parsed: nlu.Parsed) -> SlotResolution:
        """Resolve the typed slots of one parsed utterance."""
        raw_device = str(parsed.slot("device", "") or "").strip()
        raw_room = str(parsed.slot("room", "") or "").strip()
        resolution = SlotResolution()
        if raw_room:
            resolution.room = self.room(raw_room)
        if raw_device and self.is_batch(raw_device):
            resolution.batch = True
            resolution.devices = tuple(self.power_devices())
        elif raw_device:
            resolution.device = self.device(raw_device)
        return resolution
