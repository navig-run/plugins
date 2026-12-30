"""The flow registry: which login/signup attempt a code belongs to.

Extraction answers "is this a code". Correlation answers the harder question — "is it
*this* code" — and that is what makes an automatic fill safe. A flow is opened when a
signup or login starts; it carries a freshly minted alias on the operator's own domain
(``nav-<id8>@cybesis.com``), the domains the target is expected to send from, and a
15-minute window.

The alias is the strong signal: the catch-all forwards any local part to the connected
mailbox, the ``To:`` header survives forwarding, so a message addressed to
``nav-1a2b3c4d@…`` correlates at 1.0. Everything else (sender domain + window) is the
fallback, at a lower confidence that can only ever *present* a code.

Codes are hot data. A code lives in the ``codes`` table only until it is taken or
expires, is never written to the audit table, and is masked everywhere it is shown.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

if TYPE_CHECKING:  # pragma: no cover — annotations only, see _gates()
    from .otp.extractor import Extraction


def _gates() -> tuple[Any, Any]:
    """The gate helpers, imported on demand.

    ``navig_email.otp`` imports ``service``, which imports this registry back, so a
    module-level ``from .otp.gates import …`` made ``import navig_email.flowreg`` fail
    with "cannot import name 'Flow' from partially initialized module" whenever the
    registry was the first thing loaded. Importing inside the call breaks the cycle: the
    registry opens on its own, and the gates are ready by the time anything correlates.
    """
    from .otp.gates import lookalike, registrable_domain

    return lookalike, registrable_domain

SCHEMA_VERSION = 1
DEFAULT_TTL_MIN = 15
ALIAS_PREFIX = "nav-"


def _now() -> float:
    return time.time()


def _utc(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


@dataclass
class Flow:
    """One attempt to log in or sign up somewhere."""

    id: str
    alias: str
    target_domain: str
    purpose: str
    page_url: str
    started_at: datetime
    expires_at: datetime
    status: str = "active"
    expected_senders: list[str] = field(default_factory=list)
    attempts: int = 0
    outcome: str = ""
    #: The gate's verdict: autofill | present | refuse (empty until a code arrives).
    decision: str = ""
    submit: bool = True

    @property
    def masked_alias(self) -> str:
        local, _, domain = self.alias.partition("@")
        return f"{local[:4]}…@{domain}" if len(local) > 6 else self.alias


@dataclass
class Code:
    """A resolved code, held in memory of the caller only."""

    value: str
    shape: str
    score: float
    expires_at: datetime

    @property
    def masked(self) -> str:
        from .otp.regexes import mask_code

        return mask_code(self.value)


def hash_code(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def new_alias(domain: str, *, token: str | None = None) -> str:
    """``nav-<8 hex>@domain`` — hyphens, not plus-addressing: signup forms accept it."""
    local = (token or uuid.uuid4().hex)[:8].lower()
    return f"{ALIAS_PREFIX}{local}@{domain.strip().lower()}"


class FlowRegistry:
    """SQLite flow registry + hot code store, scoped to one mailbox/space."""

    def __init__(
        self,
        path: str | Path,
        *,
        alias_domain: str = "cybesis.com",
        ttl_min: int = DEFAULT_TTL_MIN,
    ) -> None:
        self.path = Path(path)
        self.alias_domain = alias_domain
        self.ttl_min = ttl_min
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        #: Hash of each code this instance consumed: ``mark_used`` runs after the row is gone.
        self._taken: dict[str, str] = {}
        self._migrate()

    # ── lifecycle ──────────────────────────────────────────────────────────

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def __enter__(self) -> "FlowRegistry":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _migrate(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS flows (
                id TEXT PRIMARY KEY,
                alias TEXT NOT NULL UNIQUE,
                target_domain TEXT NOT NULL,
                purpose TEXT NOT NULL DEFAULT 'login',
                page_url TEXT NOT NULL DEFAULT '',
                started_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                expected_senders TEXT NOT NULL DEFAULT '[]',
                attempts INTEGER NOT NULL DEFAULT 0,
                outcome TEXT NOT NULL DEFAULT '',
                submit INTEGER NOT NULL DEFAULT 1
            );
            CREATE INDEX IF NOT EXISTS flows_status ON flows(status, expires_at);
            CREATE TABLE IF NOT EXISTS codes (
                flow_id TEXT PRIMARY KEY REFERENCES flows(id) ON DELETE CASCADE,
                value TEXT NOT NULL,
                value_hash TEXT NOT NULL,
                shape TEXT NOT NULL DEFAULT '',
                score REAL NOT NULL DEFAULT 0,
                expires_at REAL NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS used (
                value_hash TEXT PRIMARY KEY,
                sender_domain TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                flow_id TEXT NOT NULL DEFAULT '',
                target_domain TEXT NOT NULL DEFAULT '',
                sender_domain TEXT NOT NULL DEFAULT '',
                masked TEXT NOT NULL DEFAULT '',
                decision TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                latency_ms INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            """
        )
        self._conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        self._conn.commit()
        self._ensure_template_columns()

    def _ensure_template_columns(self) -> None:
        """Add the learning columns to a registry created before template learning existed."""
        columns = {str(row["name"]) for row in self._conn.execute("PRAGMA table_info(flows)")}
        for name, ddl in (
            ("learn_sender", "TEXT NOT NULL DEFAULT ''"),
            ("learn_shape", "TEXT NOT NULL DEFAULT ''"),
            ("learn_subject", "TEXT NOT NULL DEFAULT ''"),
            ("learn_anchor", "TEXT NOT NULL DEFAULT ''"),
            #: The gate's verdict for this flow (autofill | present | refuse) — the reason
            #: alone cannot tell a held-for-confirmation code from a refused one.
            ("decision", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in columns:
                self._conn.execute(f"ALTER TABLE flows ADD COLUMN {name} {ddl}")
        self._conn.commit()

    # ── flows ──────────────────────────────────────────────────────────────

    def open_flow(
        self,
        target_domain: str,
        *,
        purpose: str = "login",
        page_url: str = "",
        expected_senders: Iterable[str] | None = None,
        alias: str | None = None,
        ttl_min: int | None = None,
        submit: bool = True,
        now: float | None = None,
    ) -> Flow:
        """Mint an alias and open a correlated window for one attempt."""
        _lookalike, registrable_domain = _gates()
        target = registrable_domain(target_domain) or str(target_domain or "").strip().lower()
        if not target:
            raise ValueError("a flow needs a target domain")
        stamp = now if now is not None else _now()
        ttl = ttl_min if ttl_min is not None else self.ttl_min
        chosen = alias or self._mint_alias()
        flow_id = uuid.uuid4().hex
        senders = [str(s).strip().lower() for s in (expected_senders or []) if str(s).strip()]
        if target not in senders:
            senders.insert(0, target)
        self._conn.execute(
            "INSERT INTO flows (id, alias, target_domain, purpose, page_url, started_at, expires_at,"
            " status, expected_senders, attempts, outcome, submit)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, 0, '', ?)",
            (
                flow_id,
                chosen,
                target,
                purpose,
                page_url,
                stamp,
                stamp + ttl * 60,
                json.dumps(senders),
                1 if submit else 0,
            ),
        )
        self._conn.commit()
        return Flow(
            id=flow_id,
            alias=chosen,
            target_domain=target,
            purpose=purpose,
            page_url=page_url,
            started_at=_utc(stamp),
            expires_at=_utc(stamp + ttl * 60),
            expected_senders=senders,
            submit=submit,
        )

    def _mint_alias(self) -> str:
        for _ in range(8):
            alias = new_alias(self.alias_domain)
            row = self._conn.execute("SELECT 1 FROM flows WHERE alias = ?", (alias,)).fetchone()
            if row is None:
                return alias
        raise RuntimeError("could not mint a unique alias")

    def flow(self, flow_id: str) -> Flow | None:
        row = self._conn.execute("SELECT * FROM flows WHERE id = ?", (str(flow_id),)).fetchone()
        return _flow_from_row(row) if row is not None else None

    def active_flows(self, *, now: float | None = None) -> list[Flow]:
        stamp = now if now is not None else _now()
        rows = self._conn.execute(
            "SELECT * FROM flows WHERE status = 'active' AND expires_at >= ? ORDER BY started_at DESC",
            (stamp,),
        ).fetchall()
        return [_flow_from_row(row) for row in rows]

    def _correlatable_flows(self, *, now: float) -> list[Flow]:
        """Every flow a new message may still belong to.

        A held or ready flow is not finished: the operator may ask the site to resend, and
        the newer code must land on the same flow.
        """
        rows = self._conn.execute(
            "SELECT * FROM flows WHERE status IN ('active', 'held', 'ready')"
            " AND expires_at >= ? ORDER BY started_at DESC",
            (now,),
        ).fetchall()
        return [_flow_from_row(row) for row in rows]

    def waiting_flows(self, *, now: float | None = None) -> list[Flow]:
        """Flows the gate did not auto-fill, while their window is still open.

        ``active_flows`` holds only flows still waiting for a first code. A code the gate merely considered plausible parks the flow as
        ``held`` and an accepted one as ``ready``; neither is a closed flow, and the
        operator must be able to see both (and why) until the window expires. Without
        this list a refused or held code was invisible in every surface: the code row
        existed but no flow claimed it.
        """
        stamp = now if now is not None else _now()
        rows = self._conn.execute(
            "SELECT * FROM flows WHERE status IN ('held', 'ready', 'refused')"
            " AND expires_at >= ? ORDER BY started_at DESC",
            (stamp,),
        ).fetchall()
        return [_flow_from_row(row) for row in rows]

    def recent_flows(self, *, limit: int = 50) -> list[Flow]:
        """Newest first, whatever their status — for learning and the CLI."""
        rows = self._conn.execute(
            "SELECT * FROM flows ORDER BY started_at DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [_flow_from_row(row) for row in rows]

    def sweep(self, *, now: float | None = None) -> int:
        """Expire stale flows and drop hot codes past their own expiry."""
        stamp = now if now is not None else _now()
        expired = self._conn.execute(
            "UPDATE flows SET status = 'expired' WHERE status = 'active' AND expires_at < ?",
            (stamp,),
        ).rowcount
        self._conn.execute("DELETE FROM codes WHERE expires_at < ?", (stamp,))
        self._conn.commit()
        return int(expired or 0)

    # ── correlation ────────────────────────────────────────────────────────

    def correlate(self, msg: dict[str, Any], *, now: float | None = None) -> tuple[Flow | None, float]:
        """The flow a message belongs to, and how sure we are (1.0 = alias match)."""
        stamp = now if now is not None else _now()
        recipients = _recipients(msg)
        active = self._correlatable_flows(now=stamp)
        for flow in active:
            if flow.alias.lower() in recipients:
                return flow, 1.0
        sender = _sender_domain(msg)
        lookalike, registrable_domain = _gates()
        for flow in active:
            if not sender:
                continue
            if any(registrable_domain(s) == registrable_domain(sender) for s in flow.expected_senders):
                return flow, 0.75
            if lookalike(sender, flow.target_domain):
                continue  # never correlate a lookalike, at any confidence
        return None, 0.0

    # ── hot codes ──────────────────────────────────────────────────────────

    def store_code(self, flow_id: str, extraction: Extraction, *, expires_at: datetime | None = None) -> None:
        """Hold the winning candidate for the fill step; replaces any older one."""
        top = extraction.top
        if top is None:
            return
        stamp = _now()
        expires = (expires_at or _utc(stamp + 10 * 60)).timestamp()
        self._conn.execute(
            "INSERT INTO codes (flow_id, value, value_hash, shape, score, expires_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(flow_id) DO UPDATE SET value = excluded.value,"
            " value_hash = excluded.value_hash, shape = excluded.shape,"
            " score = excluded.score, expires_at = excluded.expires_at, created_at = excluded.created_at",
            (flow_id, top.value, hash_code(top.value), top.shape, float(top.score), expires, stamp),
        )
        self._conn.commit()

    def peek_code(self, flow_id: str) -> Code | None:
        """Read the flow's code without taking it (display only)."""
        row = self._conn.execute("SELECT * FROM codes WHERE flow_id = ?", (str(flow_id),)).fetchone()
        if row is None:
            return None
        return Code(
            value=str(row["value"]),
            shape=str(row["shape"]),
            score=float(row["score"]),
            expires_at=_utc(float(row["expires_at"])),
        )

    def take_code(self, flow_id: str) -> Code | None:
        """Read and immediately purge the flow's code (one-shot, never persisted after).

        An expired code is purged and not returned: a watch ``sweep`` may not have run yet.
        """
        row = self._conn.execute("SELECT * FROM codes WHERE flow_id = ?", (str(flow_id),)).fetchone()
        if row is None:
            return None
        self._conn.execute("DELETE FROM codes WHERE flow_id = ?", (str(flow_id),))
        self._conn.commit()
        if float(row["expires_at"]) < _now():
            return None
        self._taken[str(flow_id)] = str(row["value_hash"])
        return Code(
            value=str(row["value"]),
            shape=str(row["shape"]),
            score=float(row["score"]),
            expires_at=_utc(float(row["expires_at"])),
        )

    def peek_masked(self, flow_id: str) -> str:
        row = self._conn.execute("SELECT value FROM codes WHERE flow_id = ?", (str(flow_id),)).fetchone()
        if row is None:
            return ""
        from .otp.regexes import mask_code

        return mask_code(str(row["value"]))

    def mark_used(self, flow_id: str, *, sender_domain: str = "") -> None:
        row = self._conn.execute("SELECT value_hash FROM codes WHERE flow_id = ?", (str(flow_id),)).fetchone()
        digest = str(row["value_hash"]) if row is not None else self._taken.get(str(flow_id), "")
        if not digest:
            return
        self._conn.execute(
            "INSERT OR REPLACE INTO used (value_hash, sender_domain, created_at) VALUES (?, ?, ?)",
            (digest, sender_domain.lower(), _now()),
        )
        self._conn.commit()

    def used_hashes(self, *, limit: int = 200) -> set[str]:
        rows = self._conn.execute(
            "SELECT value_hash FROM used ORDER BY created_at DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return {str(row["value_hash"]) for row in rows}

    def set_submit(self, flow_id: str, allowed: bool) -> None:
        """What the gate allows for the code the flow now holds."""
        self._conn.execute(
            "UPDATE flows SET submit = ? WHERE id = ?", (1 if allowed else 0, str(flow_id))
        )
        self._conn.commit()

    # ── outcomes & audit ───────────────────────────────────────────────────

    def remember_template(
        self,
        flow_id: str,
        *,
        sender_domain: str,
        shape: str,
        subject_family: str,
        anchor: str = "",
    ) -> None:
        """Stage what a confirmed fill teaches about this sender (learned on success only)."""
        self._conn.execute(
            "UPDATE flows SET learn_sender = ?, learn_shape = ?, learn_subject = ?,"
            " learn_anchor = ? WHERE id = ?",
            (sender_domain.lower(), shape, subject_family, anchor, str(flow_id)),
        )
        self._conn.commit()

    def learn_pending(self, flow_id: str) -> dict[str, str] | None:
        """The staged template for a flow, if the extractor recorded one."""
        row = self._conn.execute(
            "SELECT learn_sender, learn_shape, learn_subject, learn_anchor, target_domain"
            " FROM flows WHERE id = ?",
            (str(flow_id),),
        ).fetchone()
        if row is None or not row["learn_sender"] or not row["learn_shape"]:
            return None
        return {
            "sender_domain": str(row["learn_sender"]),
            "shape": str(row["learn_shape"]),
            "subject_family": str(row["learn_subject"]),
            "anchor": str(row["learn_anchor"]),
            "target_domain": str(row["target_domain"]),
        }

    def record_outcome(
        self,
        flow_id: str,
        status: str,
        *,
        reason: str = "",
        masked: str = "",
        sender_domain: str = "",
        decision: str = "",
        latency_ms: int = 0,
    ) -> None:
        flow = self.flow(flow_id)
        if flow is None:
            return
        self._conn.execute(
            "UPDATE flows SET status = ?, outcome = ?, decision = ?,"
            " attempts = CASE WHEN ? = 'attempt' THEN attempts + 1 ELSE attempts END WHERE id = ?",
            (status, reason, decision or status, status, flow_id),
        )
        self._conn.execute(
            "INSERT INTO audit (flow_id, target_domain, sender_domain, masked, decision, reason,"
            " latency_ms, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (flow_id, flow.target_domain, sender_domain.lower(), masked, decision or status,
             reason, int(latency_ms), _now()),
        )
        if status == "dropped":  # discarded by the operator: the code must not stay usable
            self._conn.execute("DELETE FROM codes WHERE flow_id = ?", (str(flow_id),))
        self._conn.commit()

    def audit(self, *, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM audit ORDER BY created_at DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(row) for row in rows]

    def stats(self) -> dict[str, Any]:
        active = self._conn.execute(
            "SELECT COUNT(*) FROM flows WHERE status = 'active'"
        ).fetchone()[0]
        total = self._conn.execute("SELECT COUNT(*) FROM flows").fetchone()[0]
        held = self._conn.execute("SELECT COUNT(*) FROM codes").fetchone()[0]
        return {"active": int(active), "flows": int(total), "codes_held": int(held)}


def _sender_domain(msg: dict[str, Any]) -> str:
    raw = str(msg.get("from") or "")
    if "@" not in raw:
        return ""
    return raw.rsplit("@", 1)[-1].strip(" >).").lower()


def _recipients(msg: dict[str, Any]) -> set[str]:
    """Every address the message was delivered to (To, Cc, Delivered-To, alias header)."""
    out: set[str] = set()
    for key in ("to", "cc"):
        for part in str(msg.get(key) or "").replace(",", " ").split():
            address = part.strip("<>;,.").lower()
            if "@" in address:
                out.add(address)
    headers = msg.get("headers") or {}
    if isinstance(headers, dict):
        for key in ("delivered-to", "x-original-to", "x-cybesis-alias", "envelope-to"):
            for part in str(headers.get(key) or "").replace(",", " ").split():
                address = part.strip("<>;,.").lower()
                if "@" in address:
                    out.add(address)
    alias = str(msg.get("alias") or "").strip().lower()
    if alias:
        out.add(alias if "@" in alias else f"{alias}@{_domain_of_alias(msg)}")
    return out


def _domain_of_alias(msg: dict[str, Any]) -> str:
    raw = str(msg.get("to") or "")
    return raw.rsplit("@", 1)[-1].strip(" >).").lower() if "@" in raw else ""


def _flow_from_row(row: sqlite3.Row) -> Flow:
    try:
        senders = json.loads(row["expected_senders"] or "[]")
    except json.JSONDecodeError:
        senders = []
    return Flow(
        id=str(row["id"]),
        alias=str(row["alias"]),
        target_domain=str(row["target_domain"]),
        purpose=str(row["purpose"]),
        page_url=str(row["page_url"]),
        started_at=_utc(float(row["started_at"])),
        expires_at=_utc(float(row["expires_at"])),
        status=str(row["status"]),
        expected_senders=[str(s) for s in senders] if isinstance(senders, list) else [],
        attempts=int(row["attempts"]),
        outcome=str(row["outcome"]),
        decision=str(row["decision"] or "") if "decision" in row.keys() else "",
        submit=bool(row["submit"]),
    )
