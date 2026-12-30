"""Lanes — the four-column session pipeline: Building → In Process → Review → Later.

The operator's VS Code window *is* the board: four editor groups, left to right, hold the
Claude Code sessions in each lane. This module owns the semantic side only — the lane
vocabulary, the WIP budget, the persisted lane/review ledger and the pure functions that
turn observations into a board. It never talks to the IDE, spawns nothing and closes nothing.

The store is additive (schema v3 on :class:`navig_agentctl.registry.AgentCtlStore`): a lane
row is bookkeeping, not execution. Only :mod:`navig_agentctl.conductor` dispatches work, and
only :mod:`navig_agentctl.review` may issue a verdict.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from navig.store.base import utcnow

#: Left to right, exactly as the operator arranged the four VS Code groups.
LANES = ("building", "in_process", "review", "later")

LANE_LABELS = {
    "building": "Building",
    "in_process": "In Process",
    "review": "Review",
    "later": "Later",
}

LANE_ORDER = {lane: index for index, lane in enumerate(LANES)}

#: Column 2 is "the ones actually working": at most this many sessions run at once.
#: Ten concurrent Claude sessions caused API ECONNRESET on this machine; the owner's
#: working range is 5-10 and five is the safe default.
DEFAULT_WIP_LIMIT = 5

#: Column headers that mean the same lane (operator vocabulary, not a second taxonomy).
_ALIASES = {
    "build": "building",
    "building": "building",
    "ready": "building",
    "queue": "building",
    "in process": "in_process",
    "in-process": "in_process",
    "inprocess": "in_process",
    "in progress": "in_process",
    "in-progress": "in_process",
    "in_progress": "in_process",
    "active": "in_process",
    "working": "in_process",
    "review": "review",
    "in review": "review",
    "done": "review",
    "finished": "review",
    "later": "later",
    "backlog": "later",
    "parked": "later",
    "deferred": "later",
}

LANE_DDL = """
CREATE TABLE IF NOT EXISTS session_lane (
    item_id     TEXT PRIMARY KEY,              -- "tab:<slug>" (stable board key)
    session_id  TEXT NOT NULL DEFAULT '',      -- Claude Code session id once resolved
    lane        TEXT NOT NULL DEFAULT 'building',
    title       TEXT NOT NULL DEFAULT '',
    group_index INTEGER NOT NULL DEFAULT -1,   -- VS Code editor group, left to right
    project_root TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',      -- vscode-groups | owner | conductor | scan
    detail      TEXT NOT NULL DEFAULT '',      -- last transition reason, operational only
    dispatched_at TEXT NOT NULL DEFAULT '',    -- when the conductor sent the finish prompt
    attempts    INTEGER NOT NULL DEFAULT 0,    -- nudges sent after the first dispatch
    position    INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_session_lane_lane ON session_lane(lane);
CREATE INDEX IF NOT EXISTS ix_session_lane_session ON session_lane(session_id);

CREATE TABLE IF NOT EXISTS session_review (
    item_id       TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL DEFAULT '',
    verdict       TEXT NOT NULL,               -- safe_to_close | blocked
    statement     TEXT NOT NULL,               -- the exact sentence a human reads
    blockers_json TEXT NOT NULL DEFAULT '[]',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    reviewed_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_session_review_verdict ON session_review(verdict);
"""


class LaneError(ValueError):
    """A lane value or item id that the ledger refuses (fail-closed)."""


def normalize_lane(value: str) -> str:
    """Map operator/alias spellings to a canonical lane; empty string when unknown."""
    text = (value or "").strip().lower()
    return _ALIASES.get(text, text if text in LANES else "")


def lane_for_group(group_index: int) -> str:
    """The lane a VS Code editor group represents (left to right)."""
    if isinstance(group_index, int) and 0 <= group_index < len(LANES):
        return LANES[group_index]
    return ""


def group_for_lane(lane: str) -> int:
    return LANE_ORDER.get(normalize_lane(lane), -1)


def _slug(text: str, limit: int = 48) -> str:
    ascii_text = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (ascii_text or "untitled")[:limit]


def item_key(session_id: str = "", title: str = "") -> str:
    """Stable ledger key: the session id when known, else a title slug.

    Title slugs can collide across groups; the caller passes a prefixed title only when it
    is already unique (the board renders one row per tab). A resolved session id always
    wins, and :meth:`LanesMixin.attach_session` re-keys the row in place.
    """
    sid = (session_id or "").strip()
    if sid:
        return f"session:{sid}"
    return f"tab:{_slug(title)}"


def validate_lane(lane: str) -> str:
    canonical = normalize_lane(lane)
    if canonical not in LANES:
        raise LaneError(f"unknown lane {lane!r}; expected one of {', '.join(LANES)}")
    return canonical


def build_board(
    items: list[dict[str, Any]],
    *,
    wip_limit: int = DEFAULT_WIP_LIMIT,
    reviews: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pure board view: items bucketed by lane, the WIP budget and the next action.

    ``reviews`` maps item_id → the latest saved review, so the Review lane can show its
    verdict (and a verdict never silently disappears from the board).
    """
    reviews = reviews or {}
    lanes: dict[str, list[dict[str, Any]]] = {lane: [] for lane in LANES}
    for row in items:
        lane = normalize_lane(str(row.get("lane") or ""))
        if lane not in lanes:
            continue
        view = dict(row)
        view["lane"] = lane
        view["lane_label"] = LANE_LABELS[lane]
        review = reviews.get(str(row.get("item_id") or ""))
        if review:
            view["review"] = review
        lanes[lane].append(view)

    for lane in LANES:
        lanes[lane].sort(key=lambda r: (int(r.get("position") or 0), str(r.get("title") or "")))

    counts = {lane: len(lanes[lane]) for lane in LANES}
    # A slot is consumed only by a card the conductor actually dispatched: the In Process
    # column is the operator's bucket and may hold many dormant tabs.
    active = sum(
        1 for row in lanes["in_process"] if str(row.get("dispatched_at") or "").strip()
    )
    over = active > wip_limit
    free = max(0, wip_limit - active)

    unresolved = [row for row in lanes["review"] if "review" not in row]
    if counts["building"] and free:
        next_action = f"dispatch {min(counts['building'], free)} building session(s)"
    elif active:
        next_action = f"observe {active} in-process session(s)"
    elif unresolved:
        next_action = f"review {len(unresolved)} session(s)"
    elif counts["building"]:
        next_action = "wait: WIP limit reached"
    else:
        next_action = "nothing to do: Building is empty"

    return {
        "lanes": lanes,
        "counts": counts,
        "wip": {"limit": wip_limit, "active": active, "free": free, "over_limit": over},
        "next_action": next_action,
        "generated_at": utcnow(),
    }


def migrate_lanes(conn: sqlite3.Connection) -> None:
    """Additive lane schema (idempotent); v4 adds the attempt counter in place."""
    conn.executescript(LANE_DDL)
    try:
        conn.execute(
            "ALTER TABLE session_lane ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
        )
    except sqlite3.OperationalError:
        pass  # column already present (fresh v4 DB or an already-migrated one)


class LanesMixin:
    """Lane + review persistence. Mixed into :class:`AgentCtlStore`; never a second store."""

    # -- lane rows ---------------------------------------------------------

    def upsert_lane(self, row: dict[str, Any]) -> str:
        """Insert/refresh one lane row and return its item_id.

        Empty incoming fields never erase known ones: the VS Code scan cannot see a
        session id before the tab is opened, and the operator's manual move must not
        forget it. A lane that changes is re-stamped with 'source'/'detail'.
        """
        lane = validate_lane(str(row.get("lane") or "building"))
        explicit = str(row.get("item_id") or "").strip()
        session_id = str(row.get("session_id") or "").strip()
        # An explicit board key IS the identity (a tab row keeps its key when its session id
        # is later resolved). Only a row without one derives a key.
        key = explicit or item_key(session_id, str(row.get("title") or ""))
        if not session_id:
            session_id = ""
        now = utcnow()
        self._write(
            """
            INSERT INTO session_lane (item_id, session_id, lane, title, group_index,
                                      project_root, source, detail, dispatched_at,
                                      position, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_id) DO UPDATE SET
                session_id = CASE WHEN excluded.session_id != ''
                    THEN excluded.session_id ELSE session_lane.session_id END,
                lane = excluded.lane,
                title = CASE WHEN excluded.title != ''
                    THEN excluded.title ELSE session_lane.title END,
                group_index = excluded.group_index,
                project_root = CASE WHEN excluded.project_root != ''
                    THEN excluded.project_root ELSE session_lane.project_root END,
                source = CASE WHEN excluded.source != ''
                    THEN excluded.source ELSE session_lane.source END,
                detail = CASE WHEN excluded.detail != ''
                    THEN excluded.detail ELSE session_lane.detail END,
                dispatched_at = COALESCE(NULLIF(excluded.dispatched_at, ''),
                                         session_lane.dispatched_at),
                position = excluded.position,
                updated_at = excluded.updated_at
            """,
            (
                key,
                session_id,
                lane,
                str(row.get("title") or ""),
                int(row.get("group_index") if row.get("group_index") is not None else -1),
                str(row.get("project_root") or ""),
                str(row.get("source") or ""),
                str(row.get("detail") or ""),
                str(row.get("dispatched_at") or ""),
                int(row.get("position") or 0),
                now,
            ),
        )
        return key

    def attach_session(self, item_id: str, session_id: str, *, title: str = "") -> str:
        """Record the session id a board row resolves to (the row key stays stable)."""
        sid = (session_id or "").strip()
        if not sid:
            return item_id
        row = self.lane(item_id)
        if row is None:
            return item_id
        self._write(
            "UPDATE session_lane SET session_id = ?, title = CASE WHEN ? != '' THEN ? "
            "ELSE title END, updated_at = ? WHERE item_id = ?",
            (sid, title or "", title or "", utcnow(), item_id),
        )
        return item_id

    def mark_dispatched(self, item_id: str, dispatched_at: str, *, note: str = "") -> bool:
        cur = self._write(
            "UPDATE session_lane SET lane = 'in_process', dispatched_at = ?, "
            "attempts = MAX(attempts, 1), detail = ?, source = 'conductor', updated_at = ? "
            "WHERE item_id = ?",
            (dispatched_at, note[:300], utcnow(), item_id),
        )
        return bool(cur.rowcount)

    def bump_attempt(self, item_id: str, dispatched_at: str, *, note: str = "") -> int:
        """Record one nudge: the card stays In Process and its attempt count grows."""
        cur = self._write(
            "UPDATE session_lane SET lane = 'in_process', dispatched_at = ?, "
            "attempts = attempts + 1, detail = ?, source = 'conductor', updated_at = ? "
            "WHERE item_id = ?",
            (dispatched_at, note[:300], utcnow(), item_id),
        )
        row = self.lane(item_id)
        return int(row.get("attempts") or 0) if cur.rowcount and row else 0

    def attempts_for(self, item_id: str) -> int:
        row = self.lane(item_id)
        return int(row.get("attempts") or 0) if row else 0

    def clear_dispatch(self, item_id: str, *, note: str = "") -> bool:
        cur = self._write(
            "UPDATE session_lane SET dispatched_at = '', detail = ?, updated_at = ? "
            "WHERE item_id = ?",
            (note[:300], utcnow(), item_id),
        )
        return bool(cur.rowcount)

    def lane(self, item_id: str) -> dict[str, Any] | None:
        row = self._read_one("SELECT * FROM session_lane WHERE item_id = ?", (item_id,))
        return dict(row) if row else None

    def lanes(self, lane: str = "") -> list[dict[str, Any]]:
        if lane:
            return [
                dict(r)
                for r in self._read_all(
                    "SELECT * FROM session_lane WHERE lane = ? "
                    "ORDER BY position, title",
                    (validate_lane(lane),),
                )
            ]
        return [
            dict(r)
            for r in self._read_all(
                "SELECT * FROM session_lane ORDER BY position, title"
            )
        ]

    def move_lane(
        self, item_id: str, lane: str, *, detail: str = "", source: str = "owner"
    ) -> bool:
        canonical = validate_lane(lane)
        cur = self._write(
            "UPDATE session_lane SET lane = ?, detail = ?, source = ?, updated_at = ? "
            "WHERE item_id = ?",
            (canonical, detail[:300], source[:40], utcnow(), item_id),
        )
        return bool(cur.rowcount)

    def drop_session_aliases(self) -> int:
        """Delete ``session:<id>`` rows that duplicate a resolved ``tab:`` row (same session).

        A resolved tab row is the card; an old session-keyed row is an alias from a previous
        keying scheme. An alias that carries a saved review is kept — a verdict is history.
        """
        rows = self.lanes()
        tab_sessions = {
            str(r.get("session_id") or "")
            for r in rows
            if str(r.get("item_id") or "").startswith("tab:") and r.get("session_id")
        }
        removed = 0
        for row in rows:
            item_id = str(row.get("item_id") or "")
            if not item_id.startswith("session:"):
                continue
            if str(row.get("session_id") or "") not in tab_sessions:
                continue
            if self.review_for(item_id) is not None:
                continue
            self._write("DELETE FROM session_lane WHERE item_id = ?", (item_id,))
            removed += 1
        return removed

    def forget_lanes(self, item_ids: set[str], *, only_source: str = "vscode-groups") -> int:
        """Delete editor-derived rows that no longer exist on the board.

        Only rows the editor scan created are candidates: a conductor-owned card
        (In Process / Review) or an operator override survives even when its tab is not
        visible in the current snapshot — lifecycle state is this ledger's job, not the
        layout's. Review rows always survive: a verdict is history.
        """
        if not item_ids:
            return 0
        placeholders = ",".join("?" for _ in item_ids)
        cur = self._write(
            f"DELETE FROM session_lane WHERE item_id NOT IN ({placeholders}) "
            "AND source = ?",
            (*tuple(item_ids), only_source),
        )
        return int(cur.rowcount or 0)

    # -- review rows -------------------------------------------------------

    def save_review(
        self,
        item_id: str,
        *,
        session_id: str,
        verdict: str,
        statement: str,
        blockers: list[str],
        evidence: dict[str, Any],
    ) -> None:
        import json

        self._write(
            """
            INSERT INTO session_review (item_id, session_id, verdict, statement,
                                        blockers_json, evidence_json, reviewed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(item_id) DO UPDATE SET
                session_id = excluded.session_id,
                verdict = excluded.verdict,
                statement = excluded.statement,
                blockers_json = excluded.blockers_json,
                evidence_json = excluded.evidence_json,
                reviewed_at = excluded.reviewed_at
            """,
            (
                item_id,
                (session_id or "").strip(),
                verdict,
                statement,
                json.dumps(blockers, ensure_ascii=False),
                json.dumps(evidence, ensure_ascii=False, default=str),
                utcnow(),
            ),
        )

    def review_for(self, item_id: str) -> dict[str, Any] | None:
        row = self._read_one("SELECT * FROM session_review WHERE item_id = ?", (item_id,))
        return _decode_review(dict(row)) if row else None

    def reviews(self) -> dict[str, dict[str, Any]]:
        return {
            str(r["item_id"]): _decode_review(dict(r))
            for r in self._read_all("SELECT * FROM session_review")
        }


def _decode_review(row: dict[str, Any]) -> dict[str, Any]:
    import json

    for key in ("blockers_json", "evidence_json"):
        raw = row.pop(key, "[]")
        field = key.replace("_json", "")
        try:
            row[field] = json.loads(raw) if raw else ([] if field == "blockers" else {})
        except ValueError:
            row[field] = [] if field == "blockers" else {}
    return row
