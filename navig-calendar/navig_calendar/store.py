"""The calendar's one store: ``<navig data dir>/calendar.db``.

Three things live here, and they have different lifetimes on purpose:

* **Source events** (``events``) — what a calendar said. An imported snapshot is read-only:
  nothing the user does to an occurrence ever rewrites these rows.
* **Commitments** (``commitments``) — what the user did with one occurrence: its status,
  a local move, a snooze, progress, the next step. An overlay keyed by the occurrence, so
  a re-import of the source keeps every one of them.
* **Intents** (``intents``) — one row per *logical* notification ("the briefing for
  4 January"), claimed before anything is sent and carrying the outcome per channel. A
  restart between the claim and the send finds the row and does not send twice.

Every row carries a ``principal``. This brain is single-owner today, so there is one; the
column is what keeps a second identity's data out of the first one's queries if that ever
changes, and what lets an unbound identity be refused rather than shown the owner's plan.

Writes go straight through ``BEGIN IMMEDIATE`` transactions — a claim that is merely queued
is not a claim.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from navig_sdk.store import BaseStore
from navig_sdk.store import utcnow as _utcnow

__all__ = ["CalendarStore", "get_store", "new_id", "reset_store"]

DB_FILENAME = "calendar.db"

#: "No end": the last-day index value of a repeating entry with no UNTIL/COUNT.
OPEN_END = "9999-12-31"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calendars (
    id                 TEXT PRIMARY KEY,
    principal          TEXT NOT NULL,
    scope              TEXT NOT NULL DEFAULT 'personal',
    name               TEXT NOT NULL DEFAULT '',
    color              TEXT NOT NULL DEFAULT '',
    kind               TEXT NOT NULL DEFAULT 'snapshot',
    source_name        TEXT NOT NULL DEFAULT '',
    source_uid_digest  TEXT NOT NULL DEFAULT '',
    source_fingerprint TEXT NOT NULL DEFAULT '',
    actionable         INTEGER NOT NULL DEFAULT 0,
    notify             INTEGER NOT NULL DEFAULT 1,
    shared             INTEGER NOT NULL DEFAULT 0,
    visible            INTEGER NOT NULL DEFAULT 1,
    timezone           TEXT NOT NULL DEFAULT '',
    revision           INTEGER NOT NULL DEFAULT 1,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    removed_at         TEXT
);
CREATE INDEX IF NOT EXISTS idx_calendars_principal ON calendars (principal, removed_at);

CREATE TABLE IF NOT EXISTS events (
    id            TEXT PRIMARY KEY,
    principal     TEXT NOT NULL,
    calendar_id   TEXT NOT NULL,
    uid           TEXT NOT NULL,
    recurrence_id TEXT NOT NULL DEFAULT '',
    all_day       INTEGER NOT NULL DEFAULT 0,
    start         TEXT NOT NULL,
    end           TEXT NOT NULL DEFAULT '',
    tzid          TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    description   TEXT NOT NULL DEFAULT '',
    location      TEXT NOT NULL DEFAULT '',
    klass         TEXT NOT NULL DEFAULT 'PUBLIC',
    transparent   INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT '',
    rrule         TEXT NOT NULL DEFAULT '',
    rdates        TEXT NOT NULL DEFAULT '[]',
    exdates       TEXT NOT NULL DEFAULT '[]',
    sequence      INTEGER NOT NULL DEFAULT 0,
    source_stamp  TEXT NOT NULL DEFAULT '',
    content_hash  TEXT NOT NULL DEFAULT '',
    source_rev    INTEGER NOT NULL DEFAULT 1,
    batch_id      TEXT NOT NULL DEFAULT '',
    first_day     TEXT NOT NULL,
    last_day      TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    removed_at    TEXT,
    UNIQUE (principal, calendar_id, uid, recurrence_id)
);
CREATE INDEX IF NOT EXISTS idx_events_range ON events (principal, first_day, last_day);
CREATE INDEX IF NOT EXISTS idx_events_calendar ON events (calendar_id, removed_at);

CREATE TABLE IF NOT EXISTS commitments (
    principal    TEXT NOT NULL,
    occ_key      TEXT NOT NULL,
    event_id     TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'planned',
    moved_to     TEXT,
    snooze_until TEXT,
    progress     TEXT NOT NULL DEFAULT '',
    blocker      TEXT NOT NULL DEFAULT '',
    next_step    TEXT NOT NULL DEFAULT '',
    note         TEXT NOT NULL DEFAULT '',
    postponed    INTEGER NOT NULL DEFAULT 0,
    revision     INTEGER NOT NULL DEFAULT 1,
    updated_at   TEXT NOT NULL,
    updated_via  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (principal, occ_key)
);
CREATE INDEX IF NOT EXISTS idx_commitments_moved ON commitments (principal, moved_to);
CREATE INDEX IF NOT EXISTS idx_commitments_event ON commitments (event_id);

CREATE TABLE IF NOT EXISTS history (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    principal TEXT NOT NULL,
    occ_key   TEXT NOT NULL,
    at        TEXT NOT NULL,
    surface   TEXT NOT NULL DEFAULT '',
    action    TEXT NOT NULL,
    detail    TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_history_occ ON history (principal, occ_key, id);

CREATE TABLE IF NOT EXISTS batches (
    id               TEXT PRIMARY KEY,
    principal        TEXT NOT NULL,
    calendar_id      TEXT NOT NULL,
    filename         TEXT NOT NULL DEFAULT '',
    fingerprint      TEXT NOT NULL DEFAULT '',
    uid_digest       TEXT NOT NULL DEFAULT '',
    counts           TEXT NOT NULL DEFAULT '{}',
    created_calendar INTEGER NOT NULL DEFAULT 0,
    committed_at     TEXT NOT NULL,
    rolled_back_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_batches_calendar ON batches (principal, calendar_id, committed_at);

CREATE TABLE IF NOT EXISTS batch_ops (
    batch_id TEXT NOT NULL,
    seq      INTEGER NOT NULL,
    op       TEXT NOT NULL,
    event_id TEXT NOT NULL,
    before   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (batch_id, seq)
);

CREATE TABLE IF NOT EXISTS intents (
    id            TEXT PRIMARY KEY,
    principal     TEXT NOT NULL,
    kind          TEXT NOT NULL,
    logical_key   TEXT NOT NULL,
    local_date    TEXT NOT NULL,
    due_at        TEXT NOT NULL,
    state         TEXT NOT NULL DEFAULT 'claimed',
    outcomes      TEXT NOT NULL DEFAULT '{}',
    attempts      INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    occ_keys      TEXT NOT NULL DEFAULT '[]',
    reason        TEXT NOT NULL DEFAULT '',
    evidence      TEXT NOT NULL DEFAULT '[]',
    title         TEXT NOT NULL DEFAULT '',
    body          TEXT NOT NULL DEFAULT '',
    optional      INTEGER NOT NULL DEFAULT 0,
    feed_id       TEXT NOT NULL DEFAULT '',
    tg_chat_id    INTEGER,
    tg_message_id INTEGER,
    answered_at   TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE (principal, logical_key)
);
CREATE INDEX IF NOT EXISTS idx_intents_day ON intents (principal, local_date, kind);
CREATE INDEX IF NOT EXISTS idx_intents_state ON intents (principal, state);
CREATE INDEX IF NOT EXISTS idx_intents_recent ON intents (principal, created_at);
CREATE INDEX IF NOT EXISTS idx_intents_msg ON intents (tg_chat_id, tg_message_id);

CREATE TABLE IF NOT EXISTS prepared (
    id          TEXT PRIMARY KEY,
    principal   TEXT NOT NULL,
    occ_key     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    content     TEXT NOT NULL DEFAULT '',
    sources     TEXT NOT NULL DEFAULT '[]',
    origin      TEXT NOT NULL DEFAULT 'deterministic',
    created_at  TEXT NOT NULL,
    fresh_until TEXT,
    stale       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_prepared_occ ON prepared (principal, occ_key, created_at);

CREATE TABLE IF NOT EXISTS prefs (
    principal  TEXT PRIMARY KEY,
    data       TEXT NOT NULL DEFAULT '{}',
    revision   INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handles (
    handle     TEXT PRIMARY KEY,
    principal  TEXT NOT NULL,
    chat_id    INTEGER NOT NULL,
    occ_key    TEXT NOT NULL DEFAULT '',
    intent_id  TEXT NOT NULL DEFAULT '',
    revision   INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_handles_expiry ON handles (expires_at);

CREATE TABLE IF NOT EXISTS notes (
    id         TEXT PRIMARY KEY,
    principal  TEXT NOT NULL,
    kind       TEXT NOT NULL,
    text       TEXT NOT NULL,
    occ_key    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_principal ON notes (principal, created_at);

CREATE TABLE IF NOT EXISTS kv (
    principal TEXT NOT NULL,
    key       TEXT NOT NULL,
    value     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (principal, key)
);
"""

_EVENT_COLUMNS = (
    "all_day", "start", "end", "tzid", "title", "description", "location", "klass",
    "transparent", "status", "rrule", "rdates", "exdates", "sequence", "source_stamp",
    "content_hash",
)
_CALENDAR_WRITABLE = {
    "name", "color", "actionable", "notify", "shared", "visible", "timezone", "scope",
    "source_name", "source_uid_digest", "source_fingerprint",
}
_COMMITMENT_WRITABLE = {
    "status", "moved_to", "snooze_until", "progress", "blocker", "next_step", "note", "postponed",
}
_JSON_EVENT = ("rdates", "exdates")
_JSON_INTENT = ("outcomes", "occ_keys", "evidence")


def new_id(prefix: str = "") -> str:
    """A short unguessable id (callback handles and occurrence links are made of these)."""
    return prefix + secrets.token_urlsafe(9).replace("-", "a").replace("_", "b")


def _loads(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class CalendarStore(BaseStore):
    """SQLite store for calendars, commitments and notification intents."""

    SCHEMA_VERSION = 1
    # No PRAGMA overrides: the base store re-applies them on every connection fetch, which
    # would double the statements of a watcher tick for a database this small.

    def __init__(self, db_path: Path | None = None) -> None:
        super().__init__(db_path or default_db_path())

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(_SCHEMA)

    def _migrate(self, conn: sqlite3.Connection, from_version: int, to_version: int) -> None:
        """Nothing yet — version 1 is the first schema."""

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Several statements, all or nothing, under the store's write lock."""
        with self._lock:
            conn = self._get_conn()
            old = conn.isolation_level
            try:
                conn.isolation_level = None
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass  # already rolled back
                raise
            finally:
                conn.isolation_level = old

    # ── calendars ────────────────────────────────────────────────────────────

    @staticmethod
    def _calendar(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        for key in ("actionable", "notify", "shared", "visible"):
            out[key] = bool(out[key])
        return out

    def list_calendars(self, principal: str, *, include_removed: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM calendars WHERE principal = ?"
        if not include_removed:
            sql += " AND removed_at IS NULL"
        rows = self._read_all(sql + " ORDER BY created_at, id", (principal,))
        return [c for c in (self._calendar(r) for r in rows) if c]

    def get_calendar(self, principal: str, calendar_id: str, *, include_removed: bool = False) -> dict[str, Any] | None:
        sql = "SELECT * FROM calendars WHERE principal = ? AND id = ?"
        if not include_removed:
            sql += " AND removed_at IS NULL"
        return self._calendar(self._read_one(sql, (principal, calendar_id)))

    def revive_calendar(self, conn: sqlite3.Connection, principal: str, calendar_id: str) -> None:
        """Bring a removed calendar back (its events return through the import's own diff)."""
        conn.execute(
            "UPDATE calendars SET removed_at = NULL, updated_at = ? WHERE principal = ? AND id = ?",
            (_utcnow(), principal, calendar_id),
        )

    def insert_calendar(self, conn: sqlite3.Connection, principal: str, fields: dict[str, Any]) -> str:
        calendar_id = fields.get("id") or new_id("cal_")
        now = _utcnow()
        conn.execute(
            "INSERT INTO calendars (id, principal, scope, name, color, kind, source_name, "
            "source_uid_digest, source_fingerprint, actionable, notify, shared, visible, timezone, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                calendar_id, principal, fields.get("scope") or "personal", fields.get("name") or "",
                fields.get("color") or "", fields.get("kind") or "snapshot",
                fields.get("source_name") or "", fields.get("source_uid_digest") or "",
                fields.get("source_fingerprint") or "", int(bool(fields.get("actionable"))),
                int(fields.get("notify", True) is not False), int(bool(fields.get("shared"))),
                int(fields.get("visible", True) is not False), fields.get("timezone") or "", now, now,
            ),
        )
        return calendar_id

    def update_calendar(
        self, principal: str, calendar_id: str, fields: dict[str, Any],
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        cols, params = [], []
        for key, value in fields.items():
            if key not in _CALENDAR_WRITABLE:
                continue
            cols.append(f"{key} = ?")
            params.append(int(bool(value)) if key in ("actionable", "notify", "shared", "visible") else value)
        if not cols:
            return False
        sql = (
            f"UPDATE calendars SET {', '.join(cols)}, revision = revision + 1, updated_at = ? "  # noqa: S608
            "WHERE principal = ? AND id = ?"
        )
        params += [_utcnow(), principal, calendar_id]
        cursor = conn.execute(sql, tuple(params)) if conn is not None else self._write(sql, tuple(params))
        return cursor.rowcount > 0

    def remove_calendar(self, conn: sqlite3.Connection, principal: str, calendar_id: str) -> None:
        now = _utcnow()
        conn.execute(
            "UPDATE calendars SET removed_at = ?, updated_at = ? WHERE principal = ? AND id = ?",
            (now, now, principal, calendar_id),
        )
        conn.execute(
            "UPDATE events SET removed_at = ?, updated_at = ? "
            "WHERE principal = ? AND calendar_id = ? AND removed_at IS NULL",
            (now, now, principal, calendar_id),
        )

    def count_events(self, principal: str, calendar_id: str | None = None) -> int:
        sql = "SELECT COUNT(*) AS n FROM events WHERE principal = ? AND removed_at IS NULL"
        params: list[Any] = [principal]
        if calendar_id:
            sql += " AND calendar_id = ?"
            params.append(calendar_id)
        row = self._read_one(sql, tuple(params))
        return int(row["n"]) if row else 0

    def has_timed_events(self, principal: str) -> bool:
        """Whether any entry has a time of day (a calendar of all-day plans has none, and
        then there is no upcoming-reminder window to compute at all)."""
        row = self._read_one(
            "SELECT 1 FROM events WHERE principal = ? AND removed_at IS NULL AND all_day = 0 LIMIT 1",
            (principal,),
        )
        return row is not None

    def principals(self) -> list[str]:
        """Every principal that has preferences — the watcher's work list."""
        return [str(r["principal"]) for r in self._read_all("SELECT principal FROM prefs ORDER BY principal")]

    # ── events ───────────────────────────────────────────────────────────────

    @staticmethod
    def _event(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        out["all_day"] = bool(out["all_day"])
        out["transparent"] = bool(out["transparent"])
        for key in _JSON_EVENT:
            out[key] = _loads(out.get(key), [])
        return out

    def events_in_range(
        self, principal: str, first: str, last: str, calendar_ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Rows whose day span touches ``[first, last]`` (inclusive ISO days)."""
        sql = (
            "SELECT * FROM events WHERE principal = ? AND removed_at IS NULL "
            "AND first_day <= ? AND last_day >= ?"
        )
        params: list[Any] = [principal, last, first]
        if calendar_ids is not None:
            if not calendar_ids:
                return []
            sql += f" AND calendar_id IN ({','.join('?' * len(calendar_ids))})"  # noqa: S608
            params += calendar_ids
        rows = self._read_all(sql + " ORDER BY first_day, start, id", tuple(params))
        return [e for e in (self._event(r) for r in rows) if e]

    def get_event(self, principal: str, event_id: str, *, include_removed: bool = False) -> dict[str, Any] | None:
        sql = "SELECT * FROM events WHERE principal = ? AND id = ?"
        if not include_removed:
            sql += " AND removed_at IS NULL"
        return self._event(self._read_one(sql, (principal, event_id)))

    def events_of_calendar(self, principal: str, calendar_id: str, *, include_removed: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events WHERE principal = ? AND calendar_id = ?"
        if not include_removed:
            sql += " AND removed_at IS NULL"
        rows = self._read_all(sql + " ORDER BY first_day, id", (principal, calendar_id))
        return [e for e in (self._event(r) for r in rows) if e]

    def master_of(self, principal: str, calendar_id: str, uid: str) -> dict[str, Any] | None:
        row = self._read_one(
            "SELECT * FROM events WHERE principal = ? AND calendar_id = ? AND uid = ? "
            "AND recurrence_id = '' AND removed_at IS NULL",
            (principal, calendar_id, uid),
        )
        return self._event(row)

    def overrides_of(self, principal: str, calendar_id: str, uid: str) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT * FROM events WHERE principal = ? AND calendar_id = ? AND uid = ? "
            "AND recurrence_id != '' AND removed_at IS NULL",
            (principal, calendar_id, uid),
        )
        return [e for e in (self._event(r) for r in rows) if e]

    def insert_event(
        self, conn: sqlite3.Connection, principal: str, calendar_id: str, event: dict[str, Any],
        *, batch_id: str, first_day: str, last_day: str,
    ) -> str:
        event_id = new_id("ev_")
        now = _utcnow()
        conn.execute(
            "INSERT INTO events (id, principal, calendar_id, uid, recurrence_id, all_day, start, end, "
            "tzid, title, description, location, klass, transparent, status, rrule, rdates, exdates, "
            "sequence, source_stamp, content_hash, batch_id, first_day, last_day, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event_id, principal, calendar_id, event["uid"], event.get("recurrence_id") or "",
                int(bool(event["all_day"])), event["start"], event.get("end") or "",
                event.get("tzid") or "", event.get("title") or "", event.get("description") or "",
                event.get("location") or "", event.get("klass") or "PUBLIC",
                int(bool(event.get("transparent"))), event.get("status") or "", event.get("rrule") or "",
                _dumps(list(event.get("rdates") or [])), _dumps(list(event.get("exdates") or [])),
                int(event.get("sequence") or 0), event.get("source_stamp") or "",
                event.get("content_hash") or "", batch_id, first_day, last_day, now, now,
            ),
        )
        return event_id

    def update_event(
        self, conn: sqlite3.Connection, event_id: str, event: dict[str, Any],
        *, batch_id: str, first_day: str, last_day: str,
    ) -> None:
        values: list[Any] = []
        for key in _EVENT_COLUMNS:
            value = event.get(key)
            if key in _JSON_EVENT:
                value = _dumps(list(value or []))
            elif key in ("all_day", "transparent"):
                value = int(bool(value))
            elif key == "sequence":
                value = int(value or 0)
            else:
                value = value or ""
            values.append(value)
        sets = ", ".join(f"{k} = ?" for k in _EVENT_COLUMNS)
        conn.execute(
            f"UPDATE events SET {sets}, source_rev = source_rev + 1, batch_id = ?, first_day = ?, "  # noqa: S608
            "last_day = ?, updated_at = ?, removed_at = NULL WHERE id = ?",
            (*values, batch_id, first_day, last_day, _utcnow(), event_id),
        )

    def restore_event(self, conn: sqlite3.Connection, before: dict[str, Any]) -> None:
        """Put one row back exactly as a batch found it (rollback)."""
        columns = [k for k in before if k != "id"]
        values = []
        for key in columns:
            value = before[key]
            if key in _JSON_EVENT:
                value = _dumps(list(value or []))
            elif key in ("all_day", "transparent"):
                value = int(bool(value))
            values.append(value)
        sets = ", ".join(f"{k} = ?" for k in columns)
        conn.execute(f"UPDATE events SET {sets} WHERE id = ?", (*values, before["id"]))  # noqa: S608

    # ── commitments (the overlay) ────────────────────────────────────────────

    def commitments_for(self, principal: str, occ_keys: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for start in range(0, len(occ_keys), 400):
            chunk = occ_keys[start : start + 400]
            rows = self._read_all(
                f"SELECT * FROM commitments WHERE principal = ? AND occ_key IN ({','.join('?' * len(chunk))})",  # noqa: S608
                (principal, *chunk),
            )
            out.update({str(r["occ_key"]): dict(r) for r in rows})
        return out

    def commitment(self, principal: str, occ_key: str) -> dict[str, Any] | None:
        row = self._read_one(
            "SELECT * FROM commitments WHERE principal = ? AND occ_key = ?", (principal, occ_key)
        )
        return dict(row) if row else None

    def commitments_moved_into(self, principal: str, first: str, last: str) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT * FROM commitments WHERE principal = ? AND moved_to IS NOT NULL "
            "AND substr(moved_to, 1, 10) >= ? AND substr(moved_to, 1, 10) <= ?",
            (principal, first, last),
        )
        return [dict(r) for r in rows]

    def commitments_with_snooze(self, principal: str, until_utc: str) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT * FROM commitments WHERE principal = ? AND snooze_until IS NOT NULL AND snooze_until <= ?",
            (principal, until_utc),
        )
        return [dict(r) for r in rows]

    def write_commitment(
        self, principal: str, occ_key: str, event_id: str, fields: dict[str, Any],
        *, surface: str, action: str, detail: dict[str, Any] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any] | None:
        """Apply *fields* and append one history row, atomically.

        Returns the new row, or ``None`` when ``expected_revision`` no longer matches —
        somebody else changed this occurrence first, and the caller must not overwrite it.
        """
        clean = {k: v for k, v in fields.items() if k in _COMMITMENT_WRITABLE}
        now = _utcnow()
        with self.tx() as conn:
            row = conn.execute(
                "SELECT * FROM commitments WHERE principal = ? AND occ_key = ?", (principal, occ_key)
            ).fetchone()
            current = int(row["revision"]) if row else 0
            if expected_revision is not None and expected_revision != current:
                return None
            if row is None:
                conn.execute(
                    "INSERT INTO commitments (principal, occ_key, event_id, updated_at, updated_via) "
                    "VALUES (?,?,?,?,?)",
                    (principal, occ_key, event_id, now, surface),
                )
            if clean:
                sets = ", ".join(f"{k} = ?" for k in clean)
                conn.execute(
                    f"UPDATE commitments SET {sets}, revision = ?, updated_at = ?, updated_via = ? "  # noqa: S608
                    "WHERE principal = ? AND occ_key = ?",
                    (*clean.values(), current + 1, now, surface, principal, occ_key),
                )
            elif row is None:
                conn.execute(
                    "UPDATE commitments SET revision = 1 WHERE principal = ? AND occ_key = ?",
                    (principal, occ_key),
                )
            conn.execute(
                "INSERT INTO history (principal, occ_key, at, surface, action, detail) VALUES (?,?,?,?,?,?)",
                (principal, occ_key, now, surface, action, _dumps(detail or {})),
            )
            fresh = conn.execute(
                "SELECT * FROM commitments WHERE principal = ? AND occ_key = ?", (principal, occ_key)
            ).fetchone()
        return dict(fresh) if fresh else None

    def history(self, principal: str, occ_key: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT * FROM history WHERE principal = ? AND occ_key = ? ORDER BY id DESC LIMIT ?",
            (principal, occ_key, int(limit)),
        )
        out = []
        for row in rows:
            item = dict(row)
            item["detail"] = _loads(item.get("detail"), {})
            out.append(item)
        return out

    def add_history(self, principal: str, occ_key: str, surface: str, action: str, detail: dict[str, Any] | None = None) -> None:
        self._write(
            "INSERT INTO history (principal, occ_key, at, surface, action, detail) VALUES (?,?,?,?,?,?)",
            (principal, occ_key, _utcnow(), surface, action, _dumps(detail or {})),
        )

    def last_activity(self, principal: str) -> str | None:
        """When the user last acted on any occurrence (never a system entry)."""
        row = self._read_one(
            "SELECT at FROM history WHERE principal = ? AND surface NOT IN ('system', 'coach') "
            "ORDER BY id DESC LIMIT 1",
            (principal,),
        )
        return str(row["at"]) if row else None

    # ── import batches ───────────────────────────────────────────────────────

    def insert_batch(self, conn: sqlite3.Connection, batch: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO batches (id, principal, calendar_id, filename, fingerprint, uid_digest, counts, "
            "created_calendar, committed_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                batch["id"], batch["principal"], batch["calendar_id"], batch.get("filename") or "",
                batch.get("fingerprint") or "", batch.get("uid_digest") or "",
                _dumps(batch.get("counts") or {}), int(bool(batch.get("created_calendar"))), _utcnow(),
            ),
        )

    def insert_batch_op(self, conn: sqlite3.Connection, batch_id: str, seq: int, op: str, event_id: str, before: dict[str, Any] | None) -> None:
        conn.execute(
            "INSERT INTO batch_ops (batch_id, seq, op, event_id, before) VALUES (?,?,?,?,?)",
            (batch_id, seq, op, event_id, _dumps(before) if before else ""),
        )

    def get_batch(self, principal: str, batch_id: str) -> dict[str, Any] | None:
        row = self._read_one("SELECT * FROM batches WHERE principal = ? AND id = ?", (principal, batch_id))
        if row is None:
            return None
        out = dict(row)
        out["counts"] = _loads(out.get("counts"), {})
        out["created_calendar"] = bool(out["created_calendar"])
        return out

    def list_batches(self, principal: str, calendar_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        sql = "SELECT * FROM batches WHERE principal = ?"
        params: list[Any] = [principal]
        if calendar_id:
            sql += " AND calendar_id = ?"
            params.append(calendar_id)
        rows = self._read_all(sql + " ORDER BY committed_at DESC LIMIT ?", (*params, int(limit)))
        out = []
        for row in rows:
            item = dict(row)
            item["counts"] = _loads(item.get("counts"), {})
            item["created_calendar"] = bool(item["created_calendar"])
            out.append(item)
        return out

    def batch_ops(self, batch_id: str) -> list[dict[str, Any]]:
        rows = self._read_all("SELECT * FROM batch_ops WHERE batch_id = ? ORDER BY seq DESC", (batch_id,))
        out = []
        for row in rows:
            item = dict(row)
            item["before"] = _loads(item.get("before"), {}) if item.get("before") else None
            out.append(item)
        return out

    def batch_by_fingerprint(self, principal: str, fingerprint: str) -> dict[str, Any] | None:
        row = self._read_one(
            "SELECT b.* FROM batches b JOIN calendars c ON c.id = b.calendar_id "
            "WHERE b.principal = ? AND b.fingerprint = ? AND b.rolled_back_at IS NULL "
            "AND c.removed_at IS NULL ORDER BY b.committed_at DESC LIMIT 1",
            (principal, fingerprint),
        )
        return dict(row) if row else None

    # ── notification intents ─────────────────────────────────────────────────

    @staticmethod
    def _intent(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        out["outcomes"] = _loads(out.get("outcomes"), {})
        out["occ_keys"] = _loads(out.get("occ_keys"), [])
        out["evidence"] = _loads(out.get("evidence"), [])
        out["optional"] = bool(out["optional"])
        return out

    def claim_intent(self, principal: str, intent: dict[str, Any]) -> dict[str, Any] | None:
        """Record one logical notification before it is sent. ``None`` = already claimed.

        The UNIQUE (principal, logical_key) row is the claim: two workers, or one worker
        after a restart, cannot both win it.
        """
        intent_id = new_id("in_")
        now = _utcnow()
        with self.tx() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO intents (id, principal, kind, logical_key, local_date, due_at, "
                "state, occ_keys, reason, evidence, title, body, optional, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    intent_id, principal, intent["kind"], intent["logical_key"], intent["local_date"],
                    intent["due_at"], intent.get("state") or "claimed",
                    _dumps(list(intent.get("occ_keys") or [])), intent.get("reason") or "",
                    _dumps(list(intent.get("evidence") or [])), intent.get("title") or "",
                    intent.get("body") or "", int(bool(intent.get("optional"))), now, now,
                ),
            )
            if cursor.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM intents WHERE id = ?", (intent_id,)).fetchone()
        return self._intent(row)

    def update_intent(self, intent_id: str, fields: dict[str, Any]) -> None:
        allowed = {
            "state", "outcomes", "attempts", "next_retry_at", "title", "body", "feed_id",
            "tg_chat_id", "tg_message_id", "answered_at", "reason", "evidence",
        }
        cols, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            cols.append(f"{key} = ?")
            params.append(_dumps(value) if key in _JSON_INTENT else value)
        if not cols:
            return
        self._write(
            f"UPDATE intents SET {', '.join(cols)}, updated_at = ? WHERE id = ?",  # noqa: S608
            (*params, _utcnow(), intent_id),
        )

    def get_intent(self, principal: str, intent_id: str) -> dict[str, Any] | None:
        return self._intent(
            self._read_one("SELECT * FROM intents WHERE principal = ? AND id = ?", (principal, intent_id))
        )

    def intent_by_key(self, principal: str, logical_key: str) -> dict[str, Any] | None:
        return self._intent(
            self._read_one(
                "SELECT * FROM intents WHERE principal = ? AND logical_key = ?", (principal, logical_key)
            )
        )

    def intent_by_message(self, chat_id: int, message_id: int) -> dict[str, Any] | None:
        return self._intent(
            self._read_one(
                "SELECT * FROM intents WHERE tg_chat_id = ? AND tg_message_id = ? ORDER BY created_at DESC LIMIT 1",
                (int(chat_id), int(message_id)),
            )
        )

    def intents_on(self, principal: str, local_date: str) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT * FROM intents WHERE principal = ? AND local_date = ? ORDER BY created_at",
            (principal, local_date),
        )
        return [i for i in (self._intent(r) for r in rows) if i]

    def intents_in_state(self, principal: str, states: tuple[str, ...], limit: int = 50) -> list[dict[str, Any]]:
        rows = self._read_all(
            f"SELECT * FROM intents WHERE principal = ? AND state IN ({','.join('?' * len(states))}) "  # noqa: S608
            "ORDER BY created_at LIMIT ?",
            (principal, *states, int(limit)),
        )
        return [i for i in (self._intent(r) for r in rows) if i]

    def recent_intents(self, principal: str, limit: int = 30, kinds: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM intents WHERE principal = ?"
        params: list[Any] = [principal]
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            params += list(kinds)
        rows = self._read_all(sql + " ORDER BY created_at DESC, rowid DESC LIMIT ?", (*params, int(limit)))
        return [i for i in (self._intent(r) for r in rows) if i]

    def intents_touching(self, principal: str, occ_key: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT * FROM intents WHERE principal = ? AND occ_keys LIKE ? ORDER BY created_at DESC LIMIT ?",
            (principal, f'%"{occ_key}"%', int(limit)),
        )
        return [i for i in (self._intent(r) for r in rows) if i]

    # ── prepared work ────────────────────────────────────────────────────────

    def add_prepared(self, principal: str, occ_key: str, item: dict[str, Any]) -> str:
        prepared_id = new_id("pr_")
        self._write(
            "INSERT INTO prepared (id, principal, occ_key, kind, title, content, sources, origin, "
            "created_at, fresh_until) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                prepared_id, principal, occ_key, item.get("kind") or "note", item.get("title") or "",
                item.get("content") or "", _dumps(list(item.get("sources") or [])),
                item.get("origin") or "deterministic", _utcnow(), item.get("fresh_until"),
            ),
        )
        return prepared_id

    def prepared_for(self, principal: str, occ_key: str) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT * FROM prepared WHERE principal = ? AND occ_key = ? ORDER BY created_at DESC, rowid DESC",
            (principal, occ_key),
        )
        out = []
        for row in rows:
            item = dict(row)
            item["sources"] = _loads(item.get("sources"), [])
            item["stale"] = bool(item["stale"])
            out.append(item)
        return out

    def prepared_counts(self, principal: str, occ_keys: list[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for start in range(0, len(occ_keys), 400):
            chunk = occ_keys[start : start + 400]
            rows = self._read_all(
                "SELECT occ_key, COUNT(*) AS n FROM prepared WHERE principal = ? "  # noqa: S608
                f"AND occ_key IN ({','.join('?' * len(chunk))}) GROUP BY occ_key",
                (principal, *chunk),
            )
            out.update({str(r["occ_key"]): int(r["n"]) for r in rows})
        return out

    def delete_prepared(self, principal: str, prepared_id: str) -> bool:
        return self._write(
            "DELETE FROM prepared WHERE principal = ? AND id = ?", (principal, prepared_id)
        ).rowcount > 0

    def mark_prepared_stale(self, principal: str, occ_key: str) -> None:
        self._write("UPDATE prepared SET stale = 1 WHERE principal = ? AND occ_key = ?", (principal, occ_key))

    # ── preferences, notes, key/values ───────────────────────────────────────

    def get_prefs(self, principal: str) -> tuple[dict[str, Any], int] | None:
        row = self._read_one("SELECT data, revision FROM prefs WHERE principal = ?", (principal,))
        if row is None:
            return None
        return _loads(row["data"], {}), int(row["revision"])

    def put_prefs(self, principal: str, data: dict[str, Any]) -> int:
        with self.tx() as conn:
            row = conn.execute("SELECT revision FROM prefs WHERE principal = ?", (principal,)).fetchone()
            revision = (int(row["revision"]) + 1) if row else 1
            conn.execute(
                "INSERT INTO prefs (principal, data, revision, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(principal) DO UPDATE SET data = excluded.data, "
                "revision = excluded.revision, updated_at = excluded.updated_at",
                (principal, _dumps(data), revision, _utcnow()),
            )
        return revision

    def add_note(self, principal: str, kind: str, text: str, occ_key: str = "") -> str:
        note_id = new_id("nt_")
        self._write(
            "INSERT INTO notes (id, principal, kind, text, occ_key, created_at) VALUES (?,?,?,?,?,?)",
            (note_id, principal, kind, text, occ_key, _utcnow()),
        )
        return note_id

    def list_notes(self, principal: str, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT * FROM notes WHERE principal = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (principal, int(limit)),
        )
        return [dict(r) for r in rows]

    def delete_note(self, principal: str, note_id: str) -> bool:
        return self._write("DELETE FROM notes WHERE principal = ? AND id = ?", (principal, note_id)).rowcount > 0

    def clear_notes(self, principal: str) -> int:
        return self._write("DELETE FROM notes WHERE principal = ?", (principal,)).rowcount

    def kv_get(self, principal: str, key: str, default: str = "") -> str:
        row = self._read_one("SELECT value FROM kv WHERE principal = ? AND key = ?", (principal, key))
        return str(row["value"]) if row else default

    def kv_set(self, principal: str, key: str, value: str) -> None:
        self._write(
            "INSERT INTO kv (principal, key, value) VALUES (?,?,?) "
            "ON CONFLICT(principal, key) DO UPDATE SET value = excluded.value",
            (principal, key, value),
        )

    # ── callback handles ─────────────────────────────────────────────────────

    def mint_handle(
        self, principal: str, chat_id: int, *, occ_key: str = "", intent_id: str = "",
        revision: int = 0, expires_at: str,
    ) -> str:
        handle = new_id()
        self._write(
            "INSERT INTO handles (handle, principal, chat_id, occ_key, intent_id, revision, expires_at, "
            "created_at) VALUES (?,?,?,?,?,?,?,?)",
            (handle, principal, int(chat_id), occ_key, intent_id, int(revision), expires_at, _utcnow()),
        )
        return handle

    def get_handle(self, handle: str) -> dict[str, Any] | None:
        row = self._read_one("SELECT * FROM handles WHERE handle = ?", (handle,))
        return dict(row) if row else None

    def purge_handles(self, before_utc: str) -> int:
        return self._write("DELETE FROM handles WHERE expires_at < ?", (before_utc,)).rowcount


# ── singleton ────────────────────────────────────────────────────────────────

_STORE: CalendarStore | None = None


def default_db_path() -> Path:
    from navig_sdk.host import data_dir  # noqa: PLC0415

    return data_dir() / DB_FILENAME


def get_store() -> CalendarStore:
    global _STORE
    if _STORE is None or _STORE.db_path != default_db_path():
        _STORE = CalendarStore()
    return _STORE


def reset_store() -> None:
    """Drop the cached store (tests, and a data dir that moved)."""
    global _STORE
    if _STORE is not None:
        try:
            _STORE.close()
        except Exception:  # noqa: BLE001 - closing is best effort
            pass
    _STORE = None
