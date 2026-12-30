"""The channel calendar — which slot goes out on which day.

The plan is declared (``broadcast.rotation`` + ``broadcast.pinned`` in
``channel.json``); this module only turns it into dated slots. Two rules that
exist because a calendar is state, not a rendering:

* extending NEVER rewrites a day that already exists — a slot that was sent
  keeps its row, and its receipt keeps referring to the same id;
* a pinned slot (an episode tied to a real date) is never spent early: when the
  rotation offers it on the wrong day, the next rotation entry is used instead.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from .workspace import BroadcastWorkspace, WorkspaceError


def _load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def build_schedule(ws: BroadcastWorkspace, days: int = 28,
                   start: datetime | None = None) -> list[dict]:
    """Extend the calendar from the last scheduled day; return all of it.

    The first new day is tomorrow (or ``start``'s day), so a run that repeats
    inside one day never adds a second slot for today.
    """
    rotation = ws.rotation
    if not rotation:
        raise WorkspaceError(
            f"{ws.path / 'channel.json'} declares no broadcast.rotation — the "
            "calendar has nothing to build from")
    sched: list[dict] = list(_load(ws.schedule_path, []) or [])
    have = {s["day"] for s in sched}
    pinned = ws.pinned
    pinned_values = set(pinned.values())

    day = (start.date() if start else ws.now().date()) + timedelta(days=1)
    i = len(sched)
    for _ in range(days):
        d = day.isoformat()
        if d not in have:
            if d in pinned:
                kind, ref = pinned[d]
            else:
                kind, ref = rotation[i % len(rotation)]
                if (kind, ref) in pinned_values and pinned.get(d) != (kind, ref):
                    i += 1                       # keep a dated episode for its date
                    kind, ref = rotation[i % len(rotation)]
                i += 1
            sched.append({
                "id": f"{d}-{kind}-{ref}",
                "day": d,
                "at": f"{d}T{ws.hour:02d}:00",
                "kind": kind,
                "ref": ref,
            })
        day += timedelta(days=1)
    sched.sort(key=lambda s: s["day"])
    ws.state_dir.mkdir(parents=True, exist_ok=True)
    ws.schedule_path.write_text(json.dumps(sched, indent=1), encoding="utf-8")
    return sched


def find_slot(ws: BroadcastWorkspace, slot_id: str) -> dict | None:
    return next((s for s in build_schedule(ws) if s["id"] == slot_id), None)


def _jsonl_ids(path: Path, key: str = "id") -> set[str]:
    out: set[str] = set()
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get(key):
            out.add(str(row[key]))
    return out


def posted_ids(ws: BroadcastWorkspace) -> set[str]:
    """Slot ids that already have a receipt — never sent twice."""
    return _jsonl_ids(ws.posted_path)


def skipped_ids(ws: BroadcastWorkspace) -> set[str]:
    folder = ws.pending_dir / "skipped"
    return {p.name for p in folder.glob("*") if p.is_dir()} if folder.is_dir() else set()


def current_pending(ws: BroadcastWorkspace) -> dict | None:
    try:
        return json.loads(ws.pending_current.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def due_slots(ws: BroadcastWorkspace, now: datetime | None = None) -> list[dict]:
    """Slots whose hour has passed and that carry no receipt."""
    stamp = (now or ws.now()).strftime("%Y-%m-%dT%H:%M")
    done = posted_ids(ws)
    return [s for s in build_schedule(ws) if s["at"] <= stamp and s["id"] not in done]


def slot_label(ws: BroadcastWorkspace, slot: dict) -> str:
    """A short human label for the in-card queue index."""
    import re

    raw = f"{slot['kind'].upper()} {slot['ref']}"
    try:
        if slot["kind"] == "ep" and ws.has_module(str(ws.modules.get("publish"))):
            posts = getattr(ws.module(str(ws.modules["publish"])), "POSTS", {}) or {}
            title = ((posts.get(slot["ref"], {}) or {}).get("title", {}) or {}).get(
                ws.language)
            if title:
                raw = f"EP {title}"
        elif slot["kind"] == "tx":
            raw = f"TX {slot['ref']}"
        elif slot["kind"] == "text":
            raw = f"Text {slot['ref']}"
    except Exception:  # noqa: BLE001 — a label is never worth failing a card
        pass
    raw = re.sub(r"\{[^}]*\}", "", raw).strip()   # live placeholders are not labels
    return raw if len(raw) <= 52 else raw[:51].rstrip(" ,.;:") + "…"


def queue_index(ws: BroadcastWorkspace, current_id: str | None = None) -> list[dict]:
    """Every post this channel will send: sent / skipped / current / upcoming."""
    done = posted_ids(ws)
    skipped = skipped_ids(ws)
    current = current_id
    if current is None:
        current = (current_pending(ws) or {}).get("slot", {}).get("id")
    today = ws.now().date().isoformat()
    rows = []
    for slot in build_schedule(ws):
        state = ("sent" if slot["id"] in done
                 else "skipped" if slot["id"] in skipped
                 else "current" if slot["id"] == current
                 else "expired" if slot["day"] < today
                 else "upcoming")
        rows.append({
            "day": slot["day"], "label": slot_label(ws, slot), "kind": slot["kind"],
            "ref": slot["ref"], "state": state, "id": slot["id"],
        })
    return rows


def write_queue_index(ws: BroadcastWorkspace, current_id: str) -> tuple[Path, int]:
    """The queue file a review card shows, plus the position of the current post."""
    rows = queue_index(ws, current_id)
    ws.state_dir.mkdir(parents=True, exist_ok=True)
    ws.queue_index_path.write_text(json.dumps(rows, ensure_ascii=False, indent=1),
                                   encoding="utf-8")
    position = next((i for i, row in enumerate(rows, 1) if row["state"] == "current"), 1)
    return ws.queue_index_path, position


def write_receipt(ws: BroadcastWorkspace, slot_id: str, message_id,
                  extra: dict | None = None) -> None:
    """Append one receipt line — additive, so older readers keep working."""
    from datetime import timezone

    ws.state_dir.mkdir(parents=True, exist_ok=True)
    row = {"id": slot_id, "message_id": message_id,
           "at": datetime.now(timezone.utc).isoformat()}
    if extra:
        row.update({k: v for k, v in extra.items() if v is not None})
    with ws.posted_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def receipts(ws: BroadcastWorkspace) -> list[dict]:
    rows: list[dict] = []
    if not ws.posted_path.is_file():
        return rows
    for line in ws.posted_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows
