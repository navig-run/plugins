"""TasksStore — one SQLite database for projects, tasks, triggers, actions and events.

Every row that belongs to a project carries ``project_id`` and every read path
in :mod:`navig_tasks.engine` is scoped by it. The store follows NAVIG's
``navig.store.base.BaseStore`` contract, so WAL, schema versioning and write
serialisation come from the shared engine — this plugin owns no database
driver of its own.

Shape:

    projects    a space/portfolio project and its display title
    tasks       the unit the operator actually works with
    triggers    a scheduled or event-driven automation, project-scoped
    actions     what one trigger does; nothing outbound runs without approval
    approvals   the human yes, bound to a snapshot of the action + context
    events      append-only, redacted log of every fire and result
    claims      durable idempotency keys (two ticks fire once)
    settings    small engine bookkeeping (e.g. an email poll seed)
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from navig.store.base import BaseStore, utcnow

from .redact import redact_mapping, redact_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id           TEXT PRIMARY KEY,
    project_id   TEXT NOT NULL,
    title        TEXT NOT NULL,
    notes        TEXT NOT NULL DEFAULT '',
    due_at       TEXT,
    recurrence   TEXT NOT NULL DEFAULT 'once',
    status       TEXT NOT NULL DEFAULT 'open',
    priority     INTEGER NOT NULL DEFAULT 2,
    owner        TEXT NOT NULL DEFAULT 'me',
    tags         TEXT NOT NULL DEFAULT '[]',
    links        TEXT NOT NULL DEFAULT '[]',
    snooze_until TEXT,
    done_at      TEXT,
    campaign_id  TEXT,
    phase        TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT 'cli',
    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id, status);
CREATE INDEX IF NOT EXISTS idx_tasks_due ON tasks(status, due_at);

CREATE TABLE IF NOT EXISTS campaigns (
    id          TEXT PRIMARY KEY,
    project_id  TEXT NOT NULL,
    title       TEXT NOT NULL,
    goal        TEXT NOT NULL DEFAULT '',
    phases      TEXT NOT NULL DEFAULT '["main"]',
    phase       TEXT,
    state       TEXT NOT NULL DEFAULT 'planned',
    budgets     TEXT NOT NULL DEFAULT '{}',
    used        TEXT NOT NULL DEFAULT '{}',
    terminal    TEXT,
    blocker     TEXT,
    checkpoint  TEXT NOT NULL DEFAULT '{}',
    receipts    TEXT NOT NULL DEFAULT '[]',
    template    TEXT NOT NULL DEFAULT '[]',
    verify      TEXT,
    workspace   TEXT,
    round       INTEGER NOT NULL DEFAULT 0,
    started_at  TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_campaigns_project ON campaigns(project_id, state);
CREATE INDEX IF NOT EXISTS idx_campaigns_state ON campaigns(state, updated_at);

CREATE TABLE IF NOT EXISTS triggers (
    id            TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL,
    kind          TEXT NOT NULL,
    config        TEXT NOT NULL DEFAULT '{}',
    enabled       INTEGER NOT NULL DEFAULT 1,
    next_run      TEXT,
    last_fired_at TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_triggers_project ON triggers(project_id, kind);

CREATE TABLE IF NOT EXISTS actions (
    id         TEXT PRIMARY KEY,
    trigger_id TEXT NOT NULL,
    kind       TEXT NOT NULL,
    config     TEXT NOT NULL DEFAULT '{}',
    enabled    INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (trigger_id) REFERENCES triggers(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_actions_trigger ON actions(trigger_id);

CREATE TABLE IF NOT EXISTS approvals (
    id          TEXT PRIMARY KEY,
    project_id  TEXT NOT NULL,
    action_id   TEXT,
    trigger_id  TEXT,
    task_id     TEXT,
    kind        TEXT NOT NULL,
    payload     TEXT NOT NULL DEFAULT '{}',
    status      TEXT NOT NULL DEFAULT 'pending',
    created_at  TEXT NOT NULL,
    decided_at  TEXT,
    executed_at TEXT,
    result      TEXT NOT NULL DEFAULT '{}',
    error       TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, created_at);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  TEXT,
    trigger_id  TEXT,
    task_id     TEXT,
    campaign_id TEXT,
    kind        TEXT NOT NULL,
    status      TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_project ON events(project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, created_at);

CREATE TABLE IF NOT EXISTS claims (
    key        TEXT PRIMARY KEY,
    claimed_at TEXT NOT NULL,
    meta       TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_JSON_COLUMNS: dict[str, tuple[str, ...]] = {
    "tasks": ("tags", "links"),
    "campaigns": ("phases", "budgets", "used", "checkpoint", "receipts", "template"),
    "triggers": ("config",),
    "actions": ("config",),
    "approvals": ("payload", "result"),
    "claims": ("meta",),
}

_LIST_COLUMNS = frozenset(
    {"tags", "links", "phases", "receipts", "template"}
)

TASK_STATUSES = ("open", "done", "snoozed", "cancelled")
TASK_OWNERS = ("me", "agent")
TRIGGER_KINDS = ("cron", "email", "telegram", "webhook", "task_due", "email_digest")
ACTION_KINDS = ("notify_telegram", "email_draft", "agent_run", "http", "shell")
PRIORITY_LABELS = {1: "high", 2: "normal", 3: "low"}
PRIORITY_VALUES = {"high": 1, "normal": 2, "low": 3}


def default_db_path() -> Path:
    """``<navig data dir>/tasks/tasks.db`` — inside the brain's data dir."""
    from navig.platform import paths

    return paths.data_dir() / "tasks" / "tasks.db"


def priority_value(value: Any) -> int:
    """``high`` / ``H`` / ``1`` → 1; unknown → 2 (normal)."""
    if isinstance(value, int) and 1 <= value <= 3:
        return value
    text = str(value or "").strip().lower()
    if text in PRIORITY_VALUES:
        return PRIORITY_VALUES[text]
    if text.isdigit() and 1 <= int(text) <= 3:
        return int(text)
    return 2


def priority_label(value: Any) -> str:
    return PRIORITY_LABELS.get(priority_value(value), "normal")


class TasksStore(BaseStore):
    """Project-scoped persistence for navig-tasks."""

    SCHEMA_VERSION = 2

    # ── schema ────────────────────────────────────────────────────────────

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(SCHEMA)
        conn.commit()
        # A database written before campaigns existed has its old ``tasks`` and
        # ``events`` tables left alone by CREATE TABLE IF NOT EXISTS. Ensuring
        # the columns here (as well as in _migrate) also covers a legacy DB that
        # somehow has no schema_version row, where BaseStore would otherwise
        # stamp the new version without running a migration.
        self._ensure_campaign_columns(conn)

    def _ensure_campaign_columns(self, conn: sqlite3.Connection) -> None:
        for table, column, ddl in (
            ("tasks", "campaign_id", "TEXT"),
            ("tasks", "phase", "TEXT"),
            ("events", "campaign_id", "TEXT"),
        ):
            if not self._has_column(conn, table, column):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        if self._has_column(conn, "tasks", "campaign_id"):
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_campaign ON tasks(campaign_id, phase)"
            )
        if self._has_column(conn, "events", "campaign_id"):
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_campaign"
                " ON events(campaign_id, created_at)"
            )
        conn.commit()

    def _migrate(self, conn: sqlite3.Connection, from_version: int, to_version: int) -> None:
        """v1 → v2: campaigns, task campaign/phase columns, event campaign_id.

        Additive and idempotent. Every step checks the real columns before
        touching the table — an older DB keeps every row.
        """
        self._ensure_campaign_columns(conn)

    @staticmethod
    def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
        try:
            rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        except sqlite3.Error:
            return False
        return any(str(row[1]) == column for row in rows)

    # ── serialisation ─────────────────────────────────────────────────────

    @staticmethod
    def decode(table: str, row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
        """Row → dict with JSON columns parsed; a torn value degrades to its empty shape."""
        if row is None:
            return None
        out: dict[str, Any] = dict(row)
        for column in _JSON_COLUMNS.get(table, ()):
            if column not in out:
                continue
            value = out[column]
            if isinstance(value, str):
                try:
                    out[column] = json.loads(value)
                except (TypeError, ValueError):
                    out[column] = [] if column in _LIST_COLUMNS else {}
            elif value is None:
                out[column] = [] if column in _LIST_COLUMNS else {}
        if table in ("triggers", "actions") and "enabled" in out:
            out["enabled"] = bool(out["enabled"])
        return out

    def decode_many(self, table: str, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        return [decoded for row in rows if (decoded := self.decode(table, row)) is not None]

    @staticmethod
    def encode(table: str, values: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in values.items():
            if key in _JSON_COLUMNS.get(table, ()) and not isinstance(value, str):
                out[key] = json.dumps(value, ensure_ascii=False, sort_keys=True)
            else:
                out[key] = value
        return out

    def upsert(self, table: str, key: dict[str, Any], values: dict[str, Any]) -> None:
        """Insert or update one row, keeping its identity (never INSERT OR REPLACE)."""
        payload = self.encode(table, {**key, **values})
        columns = list(payload)
        where = " AND ".join(f"{column} = ?" for column in key)
        existing = self._read_one(f"SELECT 1 FROM {table} WHERE {where}", tuple(key.values()))
        if existing:
            sets = ", ".join(f"{column} = ?" for column in columns if column not in key)
            if not sets:
                return
            params = tuple(payload[column] for column in columns if column not in key)
            self._write(f"UPDATE {table} SET {sets} WHERE {where}", params + tuple(key.values()))
        else:
            self._write(
                f"INSERT INTO {table} ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                tuple(payload[column] for column in columns),
            )

    # ── projects ──────────────────────────────────────────────────────────

    def list_projects(self) -> list[dict[str, Any]]:
        rows = self._read_all("SELECT * FROM projects ORDER BY title COLLATE NOCASE")
        return [dict(row) for row in rows]

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        row = self._read_one(
            "SELECT * FROM projects WHERE id = ? OR lower(title) = lower(?) LIMIT 1",
            (project_id, project_id),
        )
        return dict(row) if row else None

    def save_project(self, project: dict[str, Any]) -> None:
        project.setdefault("created_at", utcnow())
        self.upsert("projects", {"id": project["id"]}, project)

    # ── campaigns ─────────────────────────────────────────────────────────

    def list_campaigns(
        self,
        *,
        project_id: str | None = None,
        state: str | tuple[str, ...] | list[str] | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if project_id:
            where.append("project_id = ?")
            params.append(project_id)
        states: tuple[str, ...] = ()
        if isinstance(state, str) and state.strip():
            states = tuple(part.strip() for part in state.split(",") if part.strip())
        elif isinstance(state, (tuple, list)) and state:
            states = tuple(str(part) for part in state)
        if states == ("all",):
            states = ()
        if states:
            where.append("state IN (" + ", ".join("?" for _ in states) + ")")
            params.extend(states)
        sql = "SELECT * FROM campaigns"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, min(5000, int(limit))))
        return self.decode_many("campaigns", self._read_all(sql, tuple(params)))

    def get_campaign(self, campaign_id: str) -> dict[str, Any] | None:
        return self.decode(
            "campaigns",
            self._read_one("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)),
        )

    def find_campaign(self, reference: str) -> dict[str, Any] | None:
        """Exact id, unique prefix, then an exact title — never an ambiguous guess."""
        ref = str(reference or "").strip()
        if not ref:
            return None
        exact = self.get_campaign(ref)
        if exact is not None:
            return exact
        rows = self._read_all(
            "SELECT * FROM campaigns WHERE id LIKE ? ORDER BY created_at DESC LIMIT 6",
            (f"{ref}%",),
        )
        if len(rows) == 1:
            return self.decode("campaigns", rows[0])
        titled = self._read_all(
            "SELECT * FROM campaigns WHERE lower(title) = lower(?) LIMIT 2", (ref,)
        )
        if len(titled) == 1:
            return self.decode("campaigns", titled[0])
        return None

    def save_campaign(self, campaign: dict[str, Any]) -> None:
        now = utcnow()
        campaign.setdefault("created_at", now)
        campaign["updated_at"] = now
        self.upsert("campaigns", {"id": campaign["id"]}, campaign)

    def update_campaign(self, campaign_id: str, values: dict[str, Any]) -> None:
        if not values:
            return
        values = {**values, "updated_at": utcnow()}
        payload = self.encode("campaigns", values)
        columns = list(payload)
        self._write(
            f"UPDATE campaigns SET {', '.join(f'{column} = ?' for column in columns)}"
            " WHERE id = ?",
            tuple(payload[column] for column in columns) + (campaign_id,),
        )

    def count_campaigns(self, *, project_id: str | None = None, state: str | None = None) -> int:
        where: list[str] = []
        params: list[Any] = []
        if project_id:
            where.append("project_id = ?")
            params.append(project_id)
        if state:
            where.append("state = ?")
            params.append(state)
        sql = "SELECT COUNT(*) FROM campaigns"
        if where:
            sql += " WHERE " + " AND ".join(where)
        row = self._read_one(sql, tuple(params))
        return int(row[0]) if row else 0

    # ── tasks ─────────────────────────────────────────────────────────────

    def list_tasks(
        self,
        *,
        project_id: str | None = None,
        status: str | tuple[str, ...] | list[str] | None = None,
        include_done: bool = False,
        due_before: str | None = None,
        campaign_id: str | None = None,
        phase: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if project_id:
            where.append("project_id = ?")
            params.append(project_id)
        if campaign_id:
            where.append("campaign_id = ?")
            params.append(campaign_id)
        if phase:
            where.append("phase = ?")
            params.append(phase)
        statuses: tuple[str, ...] = ()
        if isinstance(status, str) and status.strip():
            statuses = tuple(part.strip() for part in status.split(",") if part.strip())
        elif isinstance(status, (tuple, list)) and status:
            statuses = tuple(str(part) for part in status)
        elif not include_done:
            statuses = ("open", "snoozed")
        if statuses:
            where.append("status IN (" + ", ".join("?" for _ in statuses) + ")")
            params.extend(statuses)
        if due_before:
            where.append("due_at IS NOT NULL AND due_at <= ?")
            params.append(due_before)
        sql = "SELECT * FROM tasks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += (
            " ORDER BY CASE status WHEN 'snoozed' THEN 0 ELSE 1 END,"
            " due_at IS NULL, due_at, priority, created_at DESC LIMIT ?"
        )
        params.append(max(1, min(5000, int(limit))))
        return self.decode_many("tasks", self._read_all(sql, tuple(params)))

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self.decode("tasks", self._read_one("SELECT * FROM tasks WHERE id = ?", (task_id,)))

    def find_task(self, reference: str) -> dict[str, Any] | None:
        """Exact id, then a unique prefix — the CLI convenience without ambiguity."""
        ref = str(reference or "").strip()
        if not ref:
            return None
        exact = self.get_task(ref)
        if exact is not None:
            return exact
        rows = self._read_all(
            "SELECT * FROM tasks WHERE id LIKE ? ORDER BY created_at DESC LIMIT 6",
            (f"{ref}%",),
        )
        if len(rows) == 1:
            return self.decode("tasks", rows[0])
        return None

    def save_task(self, task: dict[str, Any]) -> None:
        now = utcnow()
        task.setdefault("created_at", now)
        task["updated_at"] = now
        self.upsert("tasks", {"id": task["id"]}, task)

    def delete_task(self, task_id: str) -> None:
        self._write("DELETE FROM tasks WHERE id = ?", (task_id,))

    def count_tasks(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        campaign_id: str | None = None,
        phase: str | None = None,
    ) -> int:
        where: list[str] = []
        params: list[Any] = []
        if project_id:
            where.append("project_id = ?")
            params.append(project_id)
        if status:
            where.append("status = ?")
            params.append(status)
        if campaign_id:
            where.append("campaign_id = ?")
            params.append(campaign_id)
        if phase:
            where.append("phase = ?")
            params.append(phase)
        sql = "SELECT COUNT(*) FROM tasks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        row = self._read_one(sql, tuple(params))
        return int(row[0]) if row else 0

    def campaign_tasks(
        self,
        campaign_id: str,
        *,
        status: str | tuple[str, ...] | list[str] | None = None,
        phase: str | None = None,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        """Every task in the campaign — done and cancelled included.

        Progress is a count over this list, so it must not inherit the CLI's
        "open work only" default.
        """
        return self.list_tasks(
            campaign_id=campaign_id,
            status=status if status is not None else TASK_STATUSES,
            include_done=True,
            phase=phase,
            limit=limit,
        )

    # ── triggers ──────────────────────────────────────────────────────────

    def list_triggers(
        self,
        *,
        project_id: str | None = None,
        kind: str | None = None,
        enabled: bool | None = None,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if project_id:
            where.append("project_id = ?")
            params.append(project_id)
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if enabled is not None:
            where.append("enabled = ?")
            params.append(1 if enabled else 0)
        sql = "SELECT * FROM triggers"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at"
        return self.decode_many("triggers", self._read_all(sql, tuple(params)))

    def get_trigger(self, trigger_id: str) -> dict[str, Any] | None:
        return self.decode(
            "triggers", self._read_one("SELECT * FROM triggers WHERE id = ?", (trigger_id,))
        )

    def find_trigger(self, reference: str) -> dict[str, Any] | None:
        ref = str(reference or "").strip()
        if not ref:
            return None
        exact = self.get_trigger(ref)
        if exact is not None:
            return exact
        rows = self._read_all(
            "SELECT * FROM triggers WHERE id LIKE ? ORDER BY created_at LIMIT 6", (f"{ref}%",)
        )
        return self.decode("triggers", rows[0]) if len(rows) == 1 else None

    def save_trigger(self, trigger: dict[str, Any]) -> None:
        now = utcnow()
        trigger.setdefault("created_at", now)
        trigger["updated_at"] = now
        self.upsert("triggers", {"id": trigger["id"]}, trigger)

    def update_trigger(self, trigger_id: str, values: dict[str, Any]) -> None:
        if not values:
            return
        values = {**values, "updated_at": utcnow()}
        payload = self.encode("triggers", values)
        columns = list(payload)
        self._write(
            f"UPDATE triggers SET {', '.join(f'{column} = ?' for column in columns)} WHERE id = ?",
            tuple(payload[column] for column in columns) + (trigger_id,),
        )

    def delete_trigger(self, trigger_id: str) -> None:
        self._write("DELETE FROM triggers WHERE id = ?", (trigger_id,))

    # ── actions ───────────────────────────────────────────────────────────

    def list_actions(
        self, *, trigger_id: str | None = None, enabled: bool | None = None
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if trigger_id:
            where.append("trigger_id = ?")
            params.append(trigger_id)
        if enabled is not None:
            where.append("enabled = ?")
            params.append(1 if enabled else 0)
        sql = "SELECT * FROM actions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at"
        return self.decode_many("actions", self._read_all(sql, tuple(params)))

    def get_action(self, action_id: str) -> dict[str, Any] | None:
        return self.decode(
            "actions", self._read_one("SELECT * FROM actions WHERE id = ?", (action_id,))
        )

    def find_action(self, reference: str) -> dict[str, Any] | None:
        ref = str(reference or "").strip()
        if not ref:
            return None
        exact = self.get_action(ref)
        if exact is not None:
            return exact
        rows = self._read_all(
            "SELECT * FROM actions WHERE id LIKE ? ORDER BY created_at LIMIT 6", (f"{ref}%",)
        )
        return self.decode("actions", rows[0]) if len(rows) == 1 else None

    def save_action(self, action: dict[str, Any]) -> None:
        now = utcnow()
        action.setdefault("created_at", now)
        action["updated_at"] = now
        self.upsert("actions", {"id": action["id"]}, action)

    def delete_action(self, action_id: str) -> None:
        self._write("DELETE FROM actions WHERE id = ?", (action_id,))

    # ── claims (idempotency) ──────────────────────────────────────────────

    def claim(self, key: str, at: str, meta: dict[str, Any] | None = None) -> bool:
        """Atomically claim *key*. True exactly once, across processes."""
        cursor = self._write(
            "INSERT OR IGNORE INTO claims (key, claimed_at, meta) VALUES (?, ?, ?)",
            (str(key), at, json.dumps(redact_mapping(meta or {}), ensure_ascii=False)),
        )
        return int(getattr(cursor, "rowcount", 0) or 0) == 1

    def claim_lease(
        self,
        key: str,
        at: str,
        expired_before: str,
        meta: dict[str, Any] | None = None,
    ) -> bool:
        """Claim *key* for a bounded window — the durable mutex a worker runs under.

        ``claim`` above is for work that must never repeat (a trigger fire), so
        its key is permanent. A lease is the opposite: it says *one process is
        working on this right now*, and it must be re-claimable after a crash.
        The two statements are atomic in SQLite: the loser's conditional
        ``UPDATE`` matches zero rows once the winner's ``claimed_at`` is newer
        than ``expired_before``. Both processes use ``BEGIN IMMEDIATE`` (see
        ``BaseStore._write``), so exactly one of them can win.
        """
        payload = json.dumps(redact_mapping(meta or {}), ensure_ascii=False)
        cursor = self._write(
            "INSERT OR IGNORE INTO claims (key, claimed_at, meta) VALUES (?, ?, ?)",
            (str(key), at, payload),
        )
        if int(getattr(cursor, "rowcount", 0) or 0) == 1:
            return True
        cursor = self._write(
            "UPDATE claims SET claimed_at = ?, meta = ? WHERE key = ? AND claimed_at <= ?",
            (at, payload, str(key), expired_before),
        )
        return int(getattr(cursor, "rowcount", 0) or 0) == 1

    def get_claim(self, key: str) -> dict[str, Any] | None:
        """The claim row (key, claimed_at, meta) — a read, never a claim."""
        return self.decode(
            "claims",
            self._read_one(
                "SELECT key, claimed_at, meta FROM claims WHERE key = ?", (str(key),)
            ),
        )

    def has_claim(self, key: str) -> bool:
        return self._read_one("SELECT 1 FROM claims WHERE key = ?", (str(key),)) is not None

    def release_claim(self, key: str) -> None:
        self._write("DELETE FROM claims WHERE key = ?", (str(key),))

    # ── events ────────────────────────────────────────────────────────────

    def add_event(
        self,
        kind: str,
        status: str,
        detail: Any = None,
        *,
        project_id: str | None = None,
        trigger_id: str | None = None,
        task_id: str | None = None,
        campaign_id: str | None = None,
        at: str | None = None,
    ) -> int:
        payload = detail if detail is not None else {}
        text = payload if isinstance(payload, str) else json.dumps(
            redact_mapping(payload), ensure_ascii=False, sort_keys=True
        )
        cursor = self._write(
            "INSERT INTO events (project_id, trigger_id, task_id, campaign_id, kind, status,"
            " detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id,
                trigger_id,
                task_id,
                campaign_id,
                kind,
                status,
                redact_text(text),
                at or utcnow(),
            ),
        )
        return int(cursor.lastrowid or 0)

    def list_events(
        self,
        *,
        project_id: str | None = None,
        kind: str | None = None,
        campaign_id: str | None = None,
        task_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if project_id:
            where.append("project_id = ?")
            params.append(project_id)
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if campaign_id:
            where.append("campaign_id = ?")
            params.append(campaign_id)
        if task_id:
            where.append("task_id = ?")
            params.append(task_id)
        sql = "SELECT * FROM events"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(1000, int(limit))))
        return [dict(row) for row in self._read_all(sql, tuple(params))]

    # ── approvals ─────────────────────────────────────────────────────────

    def save_approval(self, approval: dict[str, Any]) -> None:
        self.upsert("approvals", {"id": approval["id"]}, approval)

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        return self.decode(
            "approvals", self._read_one("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        )

    def find_approval(self, reference: str) -> dict[str, Any] | None:
        ref = str(reference or "").strip()
        if not ref:
            return None
        exact = self.get_approval(ref)
        if exact is not None:
            return exact
        rows = self._read_all(
            "SELECT * FROM approvals WHERE id LIKE ? ORDER BY created_at DESC LIMIT 6",
            (f"{ref}%",),
        )
        return self.decode("approvals", rows[0]) if len(rows) == 1 else None

    def list_approvals(
        self, *, status: str | None = "pending", limit: int = 50
    ) -> list[dict[str, Any]]:
        params: list[Any] = []
        sql = "SELECT * FROM approvals"
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(500, int(limit))))
        return self.decode_many("approvals", self._read_all(sql, tuple(params)))

    # ── settings ──────────────────────────────────────────────────────────

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self._read_one("SELECT value FROM settings WHERE key = ?", (key,))
        if not row:
            return default
        try:
            return json.loads(row[0])
        except (TypeError, ValueError):
            return default

    def set_setting(self, key: str, value: Any) -> None:
        self.upsert(
            "settings",
            {"key": key},
            {"value": json.dumps(value, ensure_ascii=False, sort_keys=True), "updated_at": utcnow()},
        )


_store: TasksStore | None = None


def get_store(db_path: Path | None = None) -> TasksStore:
    """The process store, or one pinned to *db_path* (tests, tools)."""
    global _store
    if db_path is not None:
        return TasksStore(db_path)
    if _store is None:
        _store = TasksStore(default_db_path())
    return _store


def reset_store() -> None:
    """Drop the singleton — tests point ``NAVIG_DATA_DIR`` at a temp dir first."""
    global _store
    _store = None


__all__ = [
    "ACTION_KINDS",
    "PRIORITY_LABELS",
    "TASK_OWNERS",
    "TASK_STATUSES",
    "TRIGGER_KINDS",
    "TasksStore",
    "default_db_path",
    "get_store",
    "priority_label",
    "priority_value",
    "reset_store",
]
