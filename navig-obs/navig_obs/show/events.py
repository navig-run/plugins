"""Watch the show profile's event feed and hand each new row to the character.

The feed (profile ``feeds.events``; a public JSON endpoint answering
``{"data": [{"kind": …, "occurredAt": ISO-8601, …}, …]}``) is the production's
list of public announcements. Every row may go to the overlay as it is (the
``events.feed`` page event) — the character reacts to its ``kind``.

Same contract as the deploy feed:

- the very first look only remembers where the feed is (no event for history);
- the cursor (newest ``occurredAt``) never moves backwards;
- after downtime only the newest ``MAX_BURST`` events fire, oldest first — a
  restart never sends the character into a ten-minute frenzy.

Why navig carries it rather than the page polling it: an OBS overlay is a
local file, its origin is ``null``, and a production's API CORS list (rightly)
does not include it. Reading server-side and pushing through ``emit_event``
needs no change to that API's security policy.

The spoken line for a row (``obs.show.events_say``) comes from the profile:
``lines.events[kind][lang]`` with ``{place}`` (the first non-empty of
``feeds.eventFields.place``, upper-cased with ``feeds.placeUpper``) and, when
``lines.eventsNamed[kind]`` exists and the row names a person
(``feeds.eventFields.person``), that line with ``{person}``. A kind without a
line (or a line needing an absent value) stays a silent beat.
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_BURST = 3


@dataclass(frozen=True)
class EventsState:
    since: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {"since": self.since}

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> EventsState:
        since = raw.get("since")
        return cls(since=since if isinstance(since, str) and since else None)


def load_state(path: Path) -> EventsState | None:
    try:
        return EventsState.from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def save_state(path: Path, state: EventsState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state.to_json()), encoding="utf-8")
    tmp.replace(path)


def feed_url(base: str, state: EventsState | None) -> str:
    """The first look asks for one row (just to find the cursor)."""
    q = (
        {"limit": "1"}
        if state is None or not state.since
        else {"since": state.since, "limit": "20"}
    )
    sep = "&" if "?" in base else "?"
    return base + sep + urllib.parse.urlencode(q)


def _profile(prof: Any) -> Any:
    if prof is not None:
        return prof
    from navig_obs.show import profile as profile_mod

    return profile_mod.active()


def tone(ev: dict[str, Any], prof: Any = None) -> str:
    """The card's colour for ``ev`` (profile ``tones``); anything else is "info"."""
    return _profile(prof).tones.get(str(ev.get("kind") or ""), "info")


def place(ev: dict[str, Any], prof: Any = None) -> str | None:
    p = _profile(prof)
    from navig_obs.show.profile import first_text

    return first_text(ev, p.get("feeds.eventFields.place") or ())


def person(ev: dict[str, Any], prof: Any = None) -> str | None:
    p = _profile(prof)
    from navig_obs.show.profile import first_text

    return first_text(ev, p.get("feeds.eventFields.person") or ())


def line(ev: dict[str, Any], lang: str = "en", prof: Any = None) -> str | None:
    """A short line to speak for ``ev`` in ``lang``, or None."""
    p = _profile(prof)
    kind = str(ev.get("kind") or "")
    where = place(ev, p)
    who = person(ev, p)
    if where and p.get("feeds.placeUpper"):
        where = where.upper()
    for table, need_person in ((p.get("lines.eventsNamed") or {}, True), (p.get("lines.events") or {}, False)):
        if need_person and not who:
            continue
        variants = table.get(kind)
        if not variants:
            continue
        template = variants.get(lang) or variants.get("en")
        if not template:
            continue
        if "{place}" in template and not where:
            continue
        return template.replace("{place}", where or "").replace("{person}", who or "")
    return None


def diff(
    prev: EventsState | None, doc: dict[str, Any]
) -> tuple[list[dict[str, Any]], EventsState]:
    """(events to emit oldest-first, the new state). ``prev=None`` = seed only."""
    rows = [
        r
        for r in (doc.get("data") or [])
        if isinstance(r, dict)
        and isinstance(r.get("occurredAt"), str)
        and r.get("kind")
    ]
    newest = max((r["occurredAt"] for r in rows), default=None)
    old = prev.since if prev else None
    # ISO-8601 UTC strings from one server compare correctly as text.
    since = max(x for x in (newest, old) if x) if (newest or old) else None
    state = EventsState(since=since)
    if prev is None:
        return [], state
    fresh = sorted(
        (r for r in rows if not old or r["occurredAt"] > old),
        key=lambda r: r["occurredAt"],
    )
    return fresh[-MAX_BURST:], state
