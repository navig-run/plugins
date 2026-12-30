"""Persistent conversation registry — the memory that survives an agent restart.

A Perplexity conversation lives in the app at ``/search/<uuid>``. That URL is the only durable
identity the app gives us, and the *active tab* is not an identity at all (the operator switches
tabs, and the next agent starts hours later). So every delegation gets a row here:

    alias          the operator-facing handle ("anchor-branding"), unique
    remote_id/url  the app's own thread identity
    project        repo identity (name) — cross-project reuse is deliberate, never incidental
    topic          subject label used for conservative matching
    task           the task category that produced it
    model/reasoning/mode  what the last successful turn actually used
    status         active | archived (archived = out of automatic selection, history intact)

SQLite because NAVIG already stores its state this way (`~/.navig/data`), it needs no daemon,
and a crash mid-request cannot corrupt a row: writes are single short transactions, and the
lease columns make two agents queue rather than interleave.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 4
#: A lease older than this is a dead agent, not a busy one.
LEASE_TTL_S = 600.0


class ThreadError(RuntimeError):
    """A thread operation the caller must decide about (ambiguous, locked, missing)."""

    def __init__(self, message: str, *, candidates: list[dict[str, Any]] | None = None,
                 hint: str = "") -> None:
        super().__init__(message)
        self.candidates = candidates or []
        self.hint = hint


def _now() -> float:
    return time.time()


def _key(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


#: The only states a conversation's lifecycle may take.
LIFECYCLES = ("temporary", "persistent", "archived", "deletion_pending")
#: States that are never automatically eligible for deletion.
PROTECTED_LIFECYCLES = ("persistent", "archived")


def artifact_list(raw: str | None) -> list[dict[str, Any]]:
    """The artifacts column as a list; a malformed value is reported as none, never invented."""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []


def default_path() -> Path:
    """``<data dir>/perplexity/threads.db`` — NAVIG's own state directory."""
    try:
        from navig_sdk.host import data_dir  # noqa: PLC0415 - standalone has no navig
    except ImportError:
        base = Path(os.environ.get("NAVIG_DATA_DIR") or (Path.home() / ".navig" / "data"))
    else:
        base = data_dir()
    return Path(base) / "perplexity" / "threads.db"


@dataclass
class Thread:
    alias: str
    remote_id: str = ""
    url: str = ""
    project: str = ""
    project_path: str = ""
    topic: str = ""
    task: str = ""
    model: str = ""
    reasoning: str = ""
    mode: str = ""
    status: str = "active"
    summary: str = ""
    #: The conversation's first prompt — the app lists a conversation by this text, so it is the
    #: one handle that survives the app forgetting an id. Set on the first successful turn.
    title: str = ""
    #: Which agent session created this — what `threads prune --session` cleans up.
    session: str = ""
    #: Which transport carried it: ``cdp`` (the desktop window owns a copy) or ``api`` (NAVIG
    #: keeps the transcript; there is no app-side conversation to delete).
    backend: str = "cdp"
    #: Why this conversation exists and how long it should live:
    #: ``temporary`` (test probes, throwaway rewrites) · ``persistent`` (project/editorial work) ·
    #: ``archived`` (kept for history, never auto-selected) · ``deletion_pending`` (a delete was
    #: requested and could not be confirmed — the row is kept for retry).
    lifecycle: str = "persistent"
    #: Files this conversation produced (JSON list of {path, kind, bytes, created_at}).
    artifacts: str = ""
    #: Why the last deletion attempt failed, when lifecycle is ``deletion_pending``.
    deletion_error: str = ""
    last_answer_ref: str = ""
    turns: int = 0
    created_at: float = 0.0
    last_used_at: float = 0.0
    #: Internal lease columns: who is using it right now, and since when.
    locked_by: str = ""
    locked_at: float = 0.0
    id: int = 0

    @property
    def leased(self) -> bool:
        return bool(self.locked_by) and (_now() - float(self.locked_at or 0)) < LEASE_TTL_S

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("created_at", "last_used_at"):
            value = float(data.get(key) or 0)
            data[key] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(value)) if value else ""
        data["artifacts"] = artifact_list(self.artifacts)
        data["lifecycle"] = self.lifecycle or "persistent"
        data["backend"] = self.backend or "cdp"
        data["leased"] = self.leased
        data.pop("locked_by", None)
        data.pop("locked_at", None)
        return data


_DDL = """
CREATE TABLE IF NOT EXISTS threads (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    alias         TEXT NOT NULL UNIQUE,
    remote_id     TEXT NOT NULL DEFAULT '',
    url           TEXT NOT NULL DEFAULT '',
    project       TEXT NOT NULL DEFAULT '',
    project_path  TEXT NOT NULL DEFAULT '',
    topic         TEXT NOT NULL DEFAULT '',
    task          TEXT NOT NULL DEFAULT '',
    model         TEXT NOT NULL DEFAULT '',
    reasoning     TEXT NOT NULL DEFAULT '',
    mode          TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'active',
    summary       TEXT NOT NULL DEFAULT '',
    title         TEXT NOT NULL DEFAULT '',
    session       TEXT NOT NULL DEFAULT '',
    lifecycle     TEXT NOT NULL DEFAULT 'persistent',
    backend       TEXT NOT NULL DEFAULT 'cdp',
    artifacts     TEXT NOT NULL DEFAULT '',
    deletion_error TEXT NOT NULL DEFAULT '',
    last_answer_ref TEXT NOT NULL DEFAULT '',
    turns         INTEGER NOT NULL DEFAULT 0,
    created_at    REAL NOT NULL DEFAULT 0,
    last_used_at  REAL NOT NULL DEFAULT 0,
    locked_by     TEXT NOT NULL DEFAULT '',
    locked_at     REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS threads_project ON threads(project, status);
CREATE INDEX IF NOT EXISTS threads_topic ON threads(project, topic);
"""


class Registry:
    """The thread registry. One connection per operation — cheap, and no stale handles."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as conn:
            conn.executescript(_DDL)
            # A registry written by an older build is upgraded in place: the extra columns are
            # additive, so nothing is lost and no export/import step is needed.
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(threads)")}
            for column in ("title", "session", "lifecycle", "artifacts", "deletion_error",
                           "backend"):
                if column not in columns:
                    conn.execute(f"ALTER TABLE threads ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            # A row from before lifecycles existed is project work by default: the safe reading,
            # because a wrongly-deleted conversation cannot be recovered.
            conn.execute("UPDATE threads SET lifecycle='persistent' WHERE lifecycle=''")
            row = conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if row is None or int(row["value"]) < SCHEMA_VERSION:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(SCHEMA_VERSION),),
                )

    # ── plumbing ─────────────────────────────────────────────────────

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            yield conn
        finally:
            conn.close()

    # ── writes ───────────────────────────────────────────────────────

    def create(
        self,
        *,
        alias: str | None = None,
        remote_id: str = "",
        url: str = "",
        project: str = "",
        project_path: str = "",
        topic: str = "",
        task: str = "",
        model: str = "",
        reasoning: str = "",
        mode: str = "",
        summary: str = "",
        title: str = "",
        session: str = "",
        lifecycle: str = "persistent",
        backend: str = "cdp",
    ) -> Thread:
        alias = self._unique_alias(alias or self._suggest_alias(topic or task or "thread"))
        now = _now()
        with self._db() as conn:
            conn.execute(
                "INSERT INTO threads(alias, remote_id, url, project, project_path, topic, task,"
                " model, reasoning, mode, summary, title, session, lifecycle, backend, created_at,"
                " last_used_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (alias, remote_id, url, project, project_path, topic, task,
                 model, reasoning, mode, summary, title, session, lifecycle, backend, now, now),
            )
            row = conn.execute("SELECT * FROM threads WHERE alias=?", (alias,)).fetchone()
        return self._to_thread(row)

    def update(self, alias: str, **fields: Any) -> Thread:
        allowed = {
            "remote_id", "url", "project", "project_path", "topic", "task", "model",
            "reasoning", "mode", "status", "summary", "title", "session", "lifecycle",
            "artifacts", "deletion_error", "backend", "last_answer_ref", "turns",
        }
        patch = {k: v for k, v in fields.items() if k in allowed}
        if patch:
            sets = ", ".join(f"{k}=?" for k in patch)
            with self._db() as conn:
                conn.execute(
                    f"UPDATE threads SET {sets}, last_used_at=? WHERE alias=?",
                    (*patch.values(), _now(), alias),
                )
        return self.get(alias)

    def touch(self, alias: str, **fields: Any) -> Thread:
        """Record a successful use (``update`` already stamps ``last_used_at``)."""
        return self.update(alias, **fields)

    def archive(self, alias: str) -> Thread:
        """Keep it for history, out of automatic selection (the app's copy stays)."""
        return self.update(alias, status="archived", lifecycle="archived")

    def resume(self, alias: str) -> Thread:
        thread = self.get(alias)
        if thread.lifecycle == "archived":
            return self.update(alias, status="active", lifecycle="persistent")
        return self.update(alias, status="active") if thread.status != "active" else thread

    def set_lifecycle(self, alias: str, lifecycle: str) -> Thread:
        """Classify a conversation: temporary / persistent / archived / deletion_pending."""
        if lifecycle not in LIFECYCLES:
            raise ThreadError(
                f"unknown lifecycle {lifecycle!r}",
                hint=f"one of {', '.join(LIFECYCLES)}",
            )
        status = "archived" if lifecycle == "archived" else "active"
        return self.update(alias, lifecycle=lifecycle, status=status)

    def add_artifact(self, alias: str, path: str, *, kind: str = "file") -> Thread:
        """Link a produced file to its conversation, so cleanup never discards provenance."""
        thread = self.get(alias)
        items = artifact_list(thread.artifacts)
        target = Path(path)
        entry = {
            "path": str(path),
            "kind": kind,
            "bytes": target.stat().st_size if target.exists() else 0,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(_now())),
        }
        items = [item for item in items if item.get("path") != str(path)] + [entry]
        return self.update(alias, artifacts=json.dumps(items))

    def mark_deletion_pending(self, alias: str, error: str) -> Thread:
        """A delete was requested and not confirmed: keep the record, say why, allow a retry."""
        return self.update(alias, lifecycle="deletion_pending", deletion_error=str(error)[:400])

    def delete(self, alias: str) -> Thread:
        """Forget one conversation (the row is removed; the app's history is a separate step)."""
        thread = self.get(alias)
        with self._db() as conn:
            conn.execute("DELETE FROM threads WHERE alias=?", (alias,))
        return thread

    def prune(
        self,
        *,
        project: str | None = None,
        session: str | None = None,
        older_than_s: float | None = None,
        title_like: str | None = None,
        include_archived: bool = False,
        include_persistent: bool = False,
        include_artifacts: bool = False,
        dry_run: bool = False,
    ) -> list[Thread]:
        """Cleanup *candidates*: temporary conversations matching a scope, never protected work.

        The policy is the point, not the query: unless asked otherwise, this returns only
        ``temporary`` conversations with no artifacts, and it never returns a conversation that
        another agent holds a lease on. ``persistent`` / ``archived`` rows and rows with artifacts
        are excluded — that is what makes "prune this session" safe when the session also created
        valuable project threads.
        """
        if project is None and session is None and older_than_s is None and title_like is None:
            raise ThreadError(
                "a prune needs a scope",
                hint="pass --session, --project, --older-than or --title",
            )
        query = "SELECT * FROM threads WHERE 1=1"
        args: list[Any] = []
        if not include_archived:
            query += " AND status='active'"
        if not include_persistent:
            allowed = list(LIFECYCLES if include_archived else
                           ("temporary", "deletion_pending"))
            query += f" AND lifecycle IN ({','.join('?' for _ in allowed)})"
            args.extend(allowed)
        if project:
            query += " AND project=?"
            args.append(project)
        if session:
            query += " AND session=?"
            args.append(session)
        if older_than_s is not None:
            query += " AND last_used_at < ?"
            args.append(_now() - float(older_than_s))
        if title_like:
            query += " AND (LOWER(title) LIKE ? OR LOWER(alias) LIKE ?)"
            needle = f"%{title_like.lower()}%"
            args.extend((needle, needle))
        query += " ORDER BY last_used_at DESC"
        with self._db() as conn:
            rows = conn.execute(query, args).fetchall()
        threads = [self._to_thread(r) for r in rows]
        if not include_artifacts:
            threads = [t for t in threads if not artifact_list(t.artifacts)]
        # A row another agent holds is not ours to delete, whatever its lifecycle says.
        now = _now()
        threads = [
            t for t in threads
            if not (t.locked_by and (now - float(t.locked_at or 0)) < LEASE_TTL_S)
        ]
        if dry_run or not threads:
            return threads
        with self._db() as conn:
            for thread in threads:
                conn.execute("DELETE FROM threads WHERE alias=?", (thread.alias,))
        return threads

    def session_summary(self) -> list[dict[str, Any]]:
        """What each agent session left behind, split by lifecycle, newest session first."""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT session, lifecycle, COUNT(*) AS n, MAX(last_used_at) AS last_used_at"
                " FROM threads GROUP BY session, lifecycle ORDER BY last_used_at DESC"
            ).fetchall()
        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            entry = grouped.setdefault(
                row["session"],
                {"session": row["session"], "threads": 0, "temporary": 0, "persistent": 0,
                 "archived": 0, "deletion_pending": 0,
                 "last_used": time.strftime("%Y-%m-%dT%H:%M:%S",
                                            time.localtime(row["last_used_at"]))
                 if row["last_used_at"] else ""},
            )
            entry["threads"] += int(row["n"])
            key = row["lifecycle"] or "persistent"
            if key in entry:
                entry[key] += int(row["n"])
        return sorted(grouped.values(), key=lambda item: item["last_used"], reverse=True)

    # ── reads ────────────────────────────────────────────────────────

    def get(self, alias: str) -> Thread:
        with self._db() as conn:
            row = conn.execute("SELECT * FROM threads WHERE alias=?", (alias,)).fetchone()
        if row is None:
            raise ThreadError(
                f"no conversation named {alias!r}",
                candidates=self.list(limit=10),
                hint="`navig perplexity threads list` shows the aliases",
            )
        return self._to_thread(row)

    def find(self, alias: str) -> Thread | None:
        try:
            return self.get(alias)
        except ThreadError:
            return None

    def list(self, *, project: str | None = None, include_archived: bool = False,
             lifecycle: str | None = None, session: str | None = None,
             limit: int = 20) -> list[dict[str, Any]]:
        query = "SELECT * FROM threads WHERE 1=1"
        args: list[Any] = []
        if project:
            query += " AND project=?"
            args.append(project)
        if session:
            query += " AND session=?"
            args.append(session)
        if lifecycle:
            query += " AND lifecycle=?"
            args.append(lifecycle)
        if not include_archived:
            query += " AND status='active'"
        query += " ORDER BY last_used_at DESC LIMIT ?"
        args.append(int(limit))
        with self._db() as conn:
            rows = conn.execute(query, args).fetchall()
        return [self._to_thread(r).as_dict() for r in rows]

    def resolve(
        self,
        *,
        alias: str | None = None,
        topic: str | None = None,
        project: str = "",
        task: str = "",
        allow_auto: bool = False,
        auto_window_s: float = 12 * 3600,
    ) -> Thread | None:
        """Find the conversation this request belongs to — or none, to start a fresh one.

        Conservative on purpose: an alias is authoritative; a topic matches exactly inside the
        project; ``auto`` reuses only when exactly ONE active thread for the project+task exists
        and was used recently. Anything ambiguous is returned as candidates, never guessed.
        """
        if alias:
            return self.get(alias)

        if topic:
            matches = [t for t in self._rows(project=project) if _key(t.topic) == _key(topic)]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise ThreadError(
                    f"{len(matches)} conversations are called topic {topic!r} in this project",
                    candidates=[t.as_dict() for t in matches],
                    hint="continue one by alias: --continue <alias>",
                )
            return None

        if not allow_auto:
            return None

        rows = [t for t in self._rows(project=project) if not task or t.task == task]
        recent = [t for t in rows if (_now() - (t.last_used_at or 0)) <= auto_window_s]
        if project and len(recent) == 1:
            return recent[0]
        return None

    # ── leases ───────────────────────────────────────────────────────

    def acquire(self, alias: str, owner: str | None = None, ttl: float = LEASE_TTL_S) -> str:
        """Take the thread's lease, or raise :class:`ThreadError` naming the holder.

        The app has one composer: two agents writing into one conversation interleave. The lease
        is a column, taken in a single conditional UPDATE, so it is atomic across processes.
        """
        owner = owner or f"pid{os.getpid()}-{uuid.uuid4().hex[:6]}"
        now = _now()
        with self._db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT alias, locked_by, locked_at FROM threads WHERE alias=?",
                               (alias,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise ThreadError(f"no conversation named {alias!r}")
            held_by, held_at = row["locked_by"], float(row["locked_at"] or 0)
            if held_by and (now - held_at) < ttl:
                conn.execute("ROLLBACK")
                raise ThreadError(
                    f"conversation {alias!r} is busy (held by {held_by} "
                    f"{int(now - held_at)}s ago)",
                    hint="wait, or use another thread with --new",
                )
            conn.execute("UPDATE threads SET locked_by=?, locked_at=? WHERE alias=?",
                         (owner, now, alias))
            conn.execute("COMMIT")
        return owner

    def release(self, alias: str, owner: str) -> None:
        with self._db() as conn:
            conn.execute("UPDATE threads SET locked_by='', locked_at=0 WHERE alias=? AND locked_by=?",
                         (alias, owner))

    @contextmanager
    def leased(self, alias: str, owner: str | None = None) -> Iterator[str]:
        owner = self.acquire(alias, owner)
        try:
            yield owner
        finally:
            self.release(alias, owner)

    # ── helpers ──────────────────────────────────────────────────────

    def _rows(self, *, project: str = "") -> list[Thread]:
        query = "SELECT * FROM threads WHERE status='active'"
        args: list[Any] = []
        if project:
            query += " AND project=?"
            args.append(project)
        query += " ORDER BY last_used_at DESC"
        with self._db() as conn:
            rows = conn.execute(query, args).fetchall()
        return [self._to_thread(r) for r in rows]

    def _unique_alias(self, base: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-") or "thread"
        slug = slug[:40]
        candidate, n = slug, 2
        with self._db() as conn:
            while conn.execute("SELECT 1 FROM threads WHERE alias=?", (candidate,)).fetchone():
                candidate = f"{slug}-{n}"
                n += 1
        return candidate

    @staticmethod
    def _suggest_alias(seed: str) -> str:
        return (seed or "thread").strip().lower()[:40]

    @staticmethod
    def _to_thread(row: sqlite3.Row) -> Thread:
        data = {k: row[k] for k in row.keys() if k in Thread.__dataclass_fields__}
        data["turns"] = int(data.get("turns") or 0)
        data["locked_at"] = float(data.get("locked_at") or 0)
        if not data.get("lifecycle"):
            data["lifecycle"] = "persistent"
        return Thread(**data)


def thread_url(remote_id: str) -> str:
    return f"http://perplexity.localhost/search/{remote_id}" if remote_id else ""


def remote_id_from_url(url: str) -> str:
    match = re.search(r"/search/([0-9a-fA-F-]{8,})", url or "")
    return match.group(1) if match else ""


def dump(thread: Thread) -> str:
    return json.dumps(thread.as_dict(), indent=2, ensure_ascii=False)
