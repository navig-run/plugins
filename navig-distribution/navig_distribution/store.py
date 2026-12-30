"""DistributionStore — the project-scoped persistence layer for NAVIG Distribution.

One SQLite database, one schema, many projects. Every row that belongs to a
project carries ``project_id`` and every read path through :mod:`service` is
scoped by it, so SCHEMA's channel research can sit beside NAVIG's without ever
bleeding lore into a developer-tool pitch.

Shape (see ``SCHEMA`` below):

    projects           a portfolio project + its distribution profile
    channels           the GLOBAL channel database (research evidence, policy)
    project_channels   many-to-many eligibility — a channel means different
                       things (and scores differently) per project
    campaigns          objective + success criteria, project-scoped
    campaign_channels  which channels a campaign targets, and in what role
    contents           a content document (ordered blocks) for one channel
    content_versions   every edit, recoverable, hash-addressed
    identities         publishing personas (never fabricated people)
    publications       the journal: one row per destination publication
    publication_attempts  ordered step log for a publication run
    approvals          the human approval, bound to an exact content hash
    analytics_events   measured outcomes (and explicit "not measured" gaps)
    research_sources   provenance for a channel fact
    scheduled_jobs     the app's own recurring maintenance rows

The store follows NAVIG's ``navig.store.base.BaseStore`` contract: WAL, schema
versioning, and write serialisation all come from the shared engine, so this
plugin never owns a database driver of its own.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from navig.store.base import BaseStore, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id                   TEXT PRIMARY KEY,
    slug                 TEXT NOT NULL UNIQUE,
    name                 TEXT NOT NULL,
    category             TEXT NOT NULL,
    secondary_categories TEXT NOT NULL DEFAULT '[]',
    status               TEXT NOT NULL DEFAULT 'draft',
    stage                TEXT NOT NULL DEFAULT 'unknown',
    website              TEXT,
    repos                TEXT NOT NULL DEFAULT '[]',
    languages            TEXT NOT NULL DEFAULT '["en"]',
    audiences            TEXT NOT NULL DEFAULT '[]',
    voice                TEXT NOT NULL DEFAULT '{}',
    canon                TEXT NOT NULL DEFAULT '{}',
    claims               TEXT NOT NULL DEFAULT '[]',
    assets               TEXT NOT NULL DEFAULT '[]',
    objectives           TEXT NOT NULL DEFAULT '[]',
    attribution          TEXT NOT NULL DEFAULT '{}',
    allowed_channels     TEXT NOT NULL DEFAULT '[]',
    forbidden_channels   TEXT NOT NULL DEFAULT '[]',
    approval_policy      TEXT NOT NULL DEFAULT '{}',
    competitors          TEXT NOT NULL DEFAULT '[]',
    constraints          TEXT NOT NULL DEFAULT '[]',
    notes                TEXT,
    verified_at          TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channels (
    id                 TEXT PRIMARY KEY,
    platform           TEXT NOT NULL,
    name               TEXT NOT NULL,
    url                TEXT NOT NULL,
    submit_url         TEXT,
    language           TEXT NOT NULL DEFAULT 'en',
    country            TEXT NOT NULL DEFAULT 'global',
    audience           TEXT NOT NULL DEFAULT '[]',
    category           TEXT NOT NULL,
    fit                TEXT,
    traffic_note       TEXT,
    activity_note      TEXT,
    submission_type    TEXT NOT NULL DEFAULT 'unknown',
    account_required   INTEGER,
    eligibility        TEXT NOT NULL DEFAULT '[]',
    self_promo_policy  TEXT,
    ai_policy          TEXT NOT NULL DEFAULT 'unknown',
    automation_policy  TEXT NOT NULL DEFAULT 'unknown',
    media_requirements TEXT,
    cost               TEXT NOT NULL DEFAULT 'unknown',
    contractual        TEXT,
    moderation         TEXT,
    risk               TEXT NOT NULL DEFAULT 'medium',
    risk_reasons       TEXT NOT NULL DEFAULT '[]',
    narrative_angle    TEXT,
    content_format     TEXT,
    campaign           TEXT,
    verify_source_url  TEXT,
    verified_at        TEXT,
    confidence         TEXT NOT NULL DEFAULT 'low',
    status             TEXT NOT NULL DEFAULT 'RESEARCHING',
    disqualifier       TEXT,
    notes              TEXT,
    owner_project      TEXT,
    social_account     TEXT,
    social_target      TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_channels_status ON channels(status);
CREATE INDEX IF NOT EXISTS idx_channels_category ON channels(category);

CREATE TABLE IF NOT EXISTS project_channels (
    project_id       TEXT NOT NULL,
    channel_id       TEXT NOT NULL,
    eligibility      TEXT NOT NULL DEFAULT 'conditional',  -- eligible | conditional | ineligible
    fit_score        INTEGER NOT NULL DEFAULT 0,
    fit_band         TEXT NOT NULL DEFAULT 'low',
    content_types    TEXT NOT NULL DEFAULT '[]',
    mode             TEXT NOT NULL DEFAULT 'manual',       -- auto | approval | manual
    priority         INTEGER NOT NULL DEFAULT 3,
    automation       INTEGER NOT NULL DEFAULT 0,
    reasons          TEXT NOT NULL DEFAULT '[]',
    exclusions       TEXT NOT NULL DEFAULT '[]',
    last_verified    TEXT,
    verified_by      TEXT,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (project_id, channel_id),
    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE,
    FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_pc_project ON project_channels(project_id);
CREATE INDEX IF NOT EXISTS idx_pc_channel ON project_channels(channel_id);

CREATE TABLE IF NOT EXISTS phases (    id            TEXT PRIMARY KEY,
    letter        TEXT,
    name          TEXT NOT NULL,
    purpose       TEXT,
    exit_criterion TEXT,
    position      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS campaigns (
    id               TEXT PRIMARY KEY,
    project_id       TEXT NOT NULL,
    name             TEXT NOT NULL,
    kind             TEXT NOT NULL DEFAULT 'general',
    objective        TEXT NOT NULL DEFAULT '',
    audience         TEXT NOT NULL DEFAULT '',
    regions          TEXT NOT NULL DEFAULT '[]',
    languages        TEXT NOT NULL DEFAULT '[]',
    status           TEXT NOT NULL DEFAULT 'proposed',
    thesis           TEXT,
    success_criteria TEXT NOT NULL DEFAULT '[]',
    budget_cents     INTEGER NOT NULL DEFAULT 0,
    starts_at        TEXT,
    ends_at          TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_campaigns_project ON campaigns(project_id);

CREATE TABLE IF NOT EXISTS campaign_channels (
    campaign_id TEXT NOT NULL,
    channel_id  TEXT NOT NULL,
    role        TEXT NOT NULL DEFAULT 'primary',
    content_id  TEXT,
    status      TEXT NOT NULL DEFAULT 'planned',
    PRIMARY KEY (campaign_id, channel_id),
    FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE,
    FOREIGN KEY (channel_id) REFERENCES channels(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS contents (
    id           TEXT PRIMARY KEY,
    project_id   TEXT NOT NULL,
    campaign_id  TEXT,
    channel_id   TEXT,
    title        TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL DEFAULT 'article',
    locale       TEXT NOT NULL DEFAULT 'en',
    status       TEXT NOT NULL DEFAULT 'draft',
    blocks       TEXT NOT NULL DEFAULT '[]',
    meta         TEXT NOT NULL DEFAULT '{}',
    content_hash TEXT NOT NULL DEFAULT '',
    legacy_hash  TEXT,
    legacy_id    TEXT,
    version      INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_contents_project ON contents(project_id);
CREATE INDEX IF NOT EXISTS idx_contents_hash ON contents(content_hash);

CREATE TABLE IF NOT EXISTS content_versions (
    content_id  TEXT NOT NULL,
    version     INTEGER NOT NULL,
    blocks      TEXT NOT NULL,
    meta        TEXT NOT NULL,
    hash        TEXT NOT NULL,
    author      TEXT NOT NULL DEFAULT 'human',
    reason      TEXT NOT NULL DEFAULT 'edit',
    created_at  TEXT NOT NULL,
    PRIMARY KEY (content_id, version),
    FOREIGN KEY (content_id) REFERENCES contents(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS identities (
    id            TEXT PRIMARY KEY,
    project_id    TEXT,
    label         TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'world',
    platforms     TEXT NOT NULL DEFAULT '[]',
    account_ref   TEXT,
    voice         TEXT NOT NULL DEFAULT '{}',
    languages     TEXT NOT NULL DEFAULT '["en"]',
    bio           TEXT,
    note          TEXT,
    restrictions  TEXT NOT NULL DEFAULT '[]',
    disclosure    TEXT,
    authorized    INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_identities_project ON identities(project_id);

CREATE TABLE IF NOT EXISTS publications (
    id               TEXT PRIMARY KEY,
    project_id       TEXT NOT NULL,
    campaign_id      TEXT,
    channel_id       TEXT NOT NULL,
    content_id       TEXT,
    content_version  INTEGER,
    content_hash     TEXT,
    identity_id      TEXT NOT NULL,
    account_ref      TEXT,
    destination      TEXT,
    mode             TEXT NOT NULL DEFAULT 'manual',
    status           TEXT NOT NULL DEFAULT 'PLANNED',
    is_update        INTEGER NOT NULL DEFAULT 0,
    url              TEXT,
    published_at     TEXT,
    scheduled_for    TEXT,
    approval_id      TEXT,
    idempotency_key  TEXT NOT NULL,
    legacy_id        TEXT,
    receipt          TEXT NOT NULL DEFAULT '{}',
    last_verified    TEXT,
    metrics          TEXT NOT NULL DEFAULT '{}',
    notes            TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE,
    FOREIGN KEY (channel_id) REFERENCES channels(id),
    FOREIGN KEY (identity_id) REFERENCES identities(id)
);
CREATE INDEX IF NOT EXISTS idx_pubs_project ON publications(project_id);
CREATE INDEX IF NOT EXISTS idx_pubs_channel ON publications(channel_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pubs_idem ON publications(idempotency_key);

CREATE TABLE IF NOT EXISTS publication_attempts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    publication_id TEXT NOT NULL,
    step           TEXT NOT NULL,
    status         TEXT NOT NULL,
    detail         TEXT,
    started_at     TEXT NOT NULL,
    finished_at    TEXT,
    FOREIGN KEY (publication_id) REFERENCES publications(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_attempts_pub ON publication_attempts(publication_id);

CREATE TABLE IF NOT EXISTS approvals (
    id            TEXT PRIMARY KEY,
    publication_id TEXT NOT NULL,
    project_id    TEXT NOT NULL,
    channel_id    TEXT NOT NULL,
    identity_id   TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    assets_hash   TEXT NOT NULL DEFAULT '',
    final_url     TEXT,
    scheduled_for TEXT,
    status        TEXT NOT NULL DEFAULT 'approved',
    approved_by   TEXT NOT NULL DEFAULT 'operator',
    approved_at   TEXT NOT NULL,
    note          TEXT,
    revoked_at    TEXT,
    expires_at    TEXT,
    FOREIGN KEY (publication_id) REFERENCES publications(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_approvals_pub ON approvals(publication_id);

CREATE TABLE IF NOT EXISTS analytics_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id     TEXT NOT NULL,
    campaign_id    TEXT,
    channel_id     TEXT,
    publication_id TEXT,
    kind           TEXT NOT NULL,
    value          REAL NOT NULL DEFAULT 1,
    url            TEXT,
    ref            TEXT,
    utm            TEXT NOT NULL DEFAULT '{}',
    source         TEXT NOT NULL DEFAULT 'import',
    occurred_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_project ON analytics_events(project_id, kind);

CREATE TABLE IF NOT EXISTS research_sources (
    id         TEXT PRIMARY KEY,
    channel_id TEXT,
    url        TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'guidelines',
    finding    TEXT,
    confidence TEXT NOT NULL DEFAULT 'low',
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sources_channel ON research_sources(channel_id);

CREATE TABLE IF NOT EXISTS scheduled_jobs (
    id         TEXT PRIMARY KEY,
    project_id TEXT,
    kind       TEXT NOT NULL,
    schedule   TEXT NOT NULL,
    payload    TEXT NOT NULL DEFAULT '{}',
    enabled    INTEGER NOT NULL DEFAULT 1,
    last_run   TEXT,
    next_run   TEXT,
    notes      TEXT
);

CREATE TABLE IF NOT EXISTS seed_runs (
    id           TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    source_ref   TEXT,
    digest       TEXT NOT NULL,
    counts       TEXT NOT NULL DEFAULT '{}',
    applied      INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# ── tester directory: one person, one identity, many campaign memberships ──
# Kept separate from the core schema so a v4 database can be migrated by
# replaying exactly this block (every statement is IF NOT EXISTS).
TESTER_SCHEMA = """
CREATE TABLE IF NOT EXISTS testers (
    id                TEXT PRIMARY KEY,
    telegram_id       TEXT UNIQUE,
    username          TEXT,
    email             TEXT,
    display_name      TEXT NOT NULL DEFAULT '',
    language          TEXT NOT NULL DEFAULT '',
    source            TEXT NOT NULL DEFAULT '',
    evidence          TEXT NOT NULL DEFAULT '[]',
    suppressed        INTEGER NOT NULL DEFAULT 0,
    suppress_scope    TEXT NOT NULL DEFAULT '',
    suppress_reason   TEXT NOT NULL DEFAULT '',
    suppressed_at     TEXT,
    last_interaction  TEXT,
    notes             TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_testers_username ON testers(username);
CREATE UNIQUE INDEX IF NOT EXISTS idx_testers_email ON testers(email)
    WHERE email IS NOT NULL AND email <> '';

CREATE TABLE IF NOT EXISTS tester_memberships (
    id               TEXT PRIMARY KEY,
    tester_id        TEXT NOT NULL,
    project_id       TEXT NOT NULL,
    platform         TEXT NOT NULL DEFAULT 'android',
    product          TEXT NOT NULL DEFAULT '',
    track            TEXT NOT NULL DEFAULT '',
    state            TEXT NOT NULL DEFAULT 'applicant',
    invitation_state TEXT NOT NULL DEFAULT 'none',
    optin_state      TEXT NOT NULL DEFAULT 'unknown',
    install_state    TEXT NOT NULL DEFAULT 'unknown',
    participation    TEXT NOT NULL DEFAULT 'active',
    verified_at      TEXT,
    verified_by      TEXT NOT NULL DEFAULT '',
    blocking_issue   TEXT NOT NULL DEFAULT '',
    feedback_status  TEXT NOT NULL DEFAULT 'none',
    next_action      TEXT NOT NULL DEFAULT '',
    updated_at       TEXT NOT NULL,
    UNIQUE (tester_id, project_id, platform),
    FOREIGN KEY (tester_id) REFERENCES testers(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_memberships_project ON tester_memberships(project_id, platform);

CREATE TABLE IF NOT EXISTS tester_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tester_id     TEXT NOT NULL,
    membership_id TEXT,
    kind          TEXT NOT NULL,
    from_value    TEXT NOT NULL DEFAULT '',
    to_value      TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT '',
    detail        TEXT NOT NULL DEFAULT '',
    evidence      TEXT,
    at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tester_events_tester ON tester_events(tester_id, at);
"""

SCHEMA = SCHEMA + TESTER_SCHEMA

#: Roster snapshots: what a platform actually said, at a known moment.
#:
#: A verification is only as good as the reading it came from, so every roster is
#: stored whole — source, read time, every entry — and memberships point at the
#: snapshot that justified them. Re-reading the same roster does not overwrite the
#: earlier one: the history is what makes "opted in continuously for 14 days" a
#: fact instead of an assumption.
VERIFICATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS verification_snapshots (
    id          TEXT PRIMARY KEY,
    platform    TEXT NOT NULL,
    source      TEXT NOT NULL,
    project_id  TEXT NOT NULL DEFAULT '',
    taken_at    TEXT NOT NULL,
    entry_count INTEGER NOT NULL DEFAULT 0,
    counts      TEXT NOT NULL DEFAULT '{}',
    note        TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snapshots_platform ON verification_snapshots(platform, taken_at);

CREATE TABLE IF NOT EXISTS verification_entries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id  TEXT NOT NULL,
    identity     TEXT NOT NULL,
    status       TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    detail       TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (snapshot_id) REFERENCES verification_snapshots(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_entries_snapshot ON verification_entries(snapshot_id);
CREATE INDEX IF NOT EXISTS idx_entries_identity ON verification_entries(identity);
"""

#: Vacation mode's intake: every inbound message, classified and kept. The state
#: machine is deliberately small (new → drafted → answered, plus suppressed and
#: needs_owner) because a restart must be able to say what happened to a message
#: without consulting anything that lives only in memory.
INTAKE_SCHEMA = """
CREATE TABLE IF NOT EXISTS intake_messages (
    id          TEXT PRIMARY KEY,
    platform    TEXT NOT NULL DEFAULT 'telegram',
    account     TEXT NOT NULL DEFAULT '',
    chat_id     TEXT NOT NULL DEFAULT '',
    sender      TEXT NOT NULL DEFAULT '',
    identity    TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL,
    intent      TEXT NOT NULL,
    confidence  REAL NOT NULL DEFAULT 0,
    matched_by  TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'new',
    draft_text  TEXT NOT NULL DEFAULT '',
    answered_at TEXT,
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_intake_state ON intake_messages(state, received_at);
CREATE INDEX IF NOT EXISTS idx_intake_intent ON intake_messages(intent, received_at);
"""

SCHEMA = SCHEMA + VERIFICATION_SCHEMA + INTAKE_SCHEMA

# Columns stored as JSON text and (de)serialised by the store.
_JSON_COLUMNS: dict[str, tuple[str, ...]] = {
    "projects": ("secondary_categories", "repos", "languages", "audiences", "voice",
                 "canon", "claims", "assets", "objectives", "attribution",
                 "allowed_channels", "forbidden_channels", "approval_policy",
                 "competitors", "constraints"),
    "channels": ("audience", "eligibility", "risk_reasons"),
    "project_channels": ("content_types", "reasons", "exclusions"),
    "campaigns": ("regions", "languages", "success_criteria"),
    "contents": ("blocks", "meta"),
    "content_versions": ("blocks", "meta"),
    "identities": ("platforms", "voice", "languages", "restrictions"),
    "publications": ("receipt", "metrics"),
    "analytics_events": ("utm",),
    "scheduled_jobs": ("payload",),
    "seed_runs": ("counts",),
    "testers": ("evidence",),
    "tester_events": ("evidence",),
    "verification_snapshots": ("counts",),
}


#: Content lifecycle statuses the editor understands.
CONTENT_STATUSES = ("DRAFT", "READY", "APPROVED", "PUBLISHED", "NEEDS_UPDATE", "ARCHIVED")

#: Columns of ``publications`` — a joined read must never be written back whole.
PUBLICATION_COLUMNS = {
    "id", "project_id", "campaign_id", "channel_id", "content_id", "content_version",
    "content_hash", "identity_id", "account_ref", "destination", "mode", "status",
    "is_update", "url", "published_at", "scheduled_for", "approval_id",
    "idempotency_key", "legacy_id", "receipt", "last_verified", "metrics", "notes",
    "created_at", "updated_at",
}


def default_db_path() -> Path:
    """``<navig data dir>/distribution/distribution.db`` — inside the brain's data dir."""
    from navig.platform import paths

    return paths.data_dir() / "distribution" / "distribution.db"


class DistributionStore(BaseStore):
    """Project-scoped store for the Distribution app."""

    SCHEMA_VERSION = 8

    # ── schema ────────────────────────────────────────────────────────────

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(SCHEMA)
        conn.commit()

    def _migrate(self, conn: sqlite3.Connection, from_version: int,
                 to_version: int) -> None:
        """v1 → v2: approvals gain the columns the gate already read.
        v2 → v3: channels gain a project's OWN accounts (owner, Social account, target).
        v3 → v4: campaigns gain a kind, so a testing wave is a first-class campaign.
        v4 → v5: the tester directory arrives (identities, memberships, event trail).
        v5 → v6: a tester gains an email (the key a platform roster can match on) and
        roster snapshots arrive, so 'verified' always names the reading behind it.
        v7 → v8: vacation mode's intake table arrives, so an inbound message is a
        stored fact before it is classified or answered."""
        if from_version < 2:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(approvals)")}
            if "revoked_at" not in columns:
                conn.execute("ALTER TABLE approvals ADD COLUMN revoked_at TEXT")
            if "expires_at" not in columns:
                conn.execute("ALTER TABLE approvals ADD COLUMN expires_at TEXT")
        if from_version < 3:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(channels)")}
            for column in ("owner_project", "social_account", "social_target"):
                if column not in columns:
                    conn.execute(f"ALTER TABLE channels ADD COLUMN {column} TEXT")
        if from_version < 4:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(campaigns)")}
            if "kind" not in columns:
                conn.execute("ALTER TABLE campaigns ADD COLUMN kind TEXT NOT NULL DEFAULT 'general'")
        if from_version < 5:
            conn.executescript(TESTER_SCHEMA)
        if from_version < 6:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(testers)")}
            if "email" not in columns:
                conn.execute("ALTER TABLE testers ADD COLUMN email TEXT")
            conn.executescript(VERIFICATION_SCHEMA)
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_testers_email ON testers(email) "
                         "WHERE email IS NOT NULL AND email <> ''")
        if from_version < 7:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(tester_events)")}
            if "evidence" not in columns:
                conn.execute("ALTER TABLE tester_events ADD COLUMN evidence TEXT")

        if from_version < 8:
            # The intake table holds inbound messages only; a fresh database got it
            # from SCHEMA, an older one gets it here without touching other data.
            conn.executescript(INTAKE_SCHEMA)

    # ── generic helpers ───────────────────────────────────────────────────

    @staticmethod
    def decode(table: str, row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
        """Row → dict, JSON columns parsed. Unknown tables pass through untouched."""
        if row is None:
            return None
        out: dict[str, Any] = dict(row)
        for col in _JSON_COLUMNS.get(table, ()):
            if col in out and isinstance(out[col], str):
                try:
                    out[col] = json.loads(out[col])
                except ValueError:
                    out[col] = None
        return out

    def decode_many(self, table: str, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        return [d for r in rows if (d := self.decode(table, r)) is not None]

    @staticmethod
    def encode(table: str, values: dict[str, Any]) -> dict[str, Any]:
        """dict → column values, JSON columns serialised (``None`` stays ``None``)."""
        out: dict[str, Any] = {}
        for key, value in values.items():
            if key in _JSON_COLUMNS.get(table, ()) and not isinstance(value, str):
                out[key] = json.dumps(value, ensure_ascii=False, sort_keys=True)
            else:
                out[key] = value
        return out

    def upsert(self, table: str, key: dict[str, Any], values: dict[str, Any]) -> None:
        """Insert-or-update one row. ``key`` identifies it; ``values`` are written.

        Deliberately not a blind ``INSERT OR REPLACE``: replacing would drop
        foreign-key children (publications → channels) on SQLite. An UPDATE on
        the existing row keeps the identity stable.
        """
        payload = self.encode(table, {**key, **values})
        cols = list(payload)
        existing = self._read_one(
            f"SELECT 1 FROM {table} WHERE " + " AND ".join(f"{k} = ?" for k in key),
            tuple(key.values()),
        )
        if existing:
            sets = ", ".join(f"{c} = ?" for c in cols if c not in key)
            if not sets:
                return
            params = tuple(payload[c] for c in cols if c not in key) + tuple(key.values())
            self._write(f"UPDATE {table} SET {sets} WHERE " + " AND ".join(f"{k} = ?" for k in key), params)
        else:
            self._write(
                f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                tuple(payload[c] for c in cols),
            )

    # ── projects ──────────────────────────────────────────────────────────

    def list_projects(self) -> list[dict[str, Any]]:
        return self.decode_many("projects", self._read_all("SELECT * FROM projects ORDER BY name"))

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        return self.decode("projects", self._read_one(
            "SELECT * FROM projects WHERE id = ? OR slug = ? LIMIT 1", (project_id, project_id)))

    def save_project(self, project: dict[str, Any]) -> None:
        now = utcnow()
        project.setdefault("created_at", now)
        project["updated_at"] = now
        self.upsert("projects", {"id": project["id"]}, project)

    def delete_project(self, project_id: str) -> None:
        self._write("DELETE FROM projects WHERE id = ?", (project_id,))

    # ── channels ──────────────────────────────────────────────────────────

    def list_channels(
        self,
        *,
        query: str | None = None,
        status: str | None = None,
        category: str | None = None,
        language: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if query:
            where.append("(name LIKE ? OR id LIKE ? OR fit LIKE ? OR notes LIKE ?)")
            like = f"%{query}%"
            params += [like, like, like, like]
        if status:
            where.append("status = ?")
            params.append(status)
        if category:
            where.append("category = ?")
            params.append(category)
        if language:
            where.append("language = ?")
            params.append(language)
        sql = "SELECT * FROM channels"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY name LIMIT ? OFFSET ?"
        params += [limit, offset]
        return self.decode_many("channels", self._read_all(sql, tuple(params)))

    def count_channels(self) -> int:
        row = self._read_one("SELECT COUNT(*) FROM channels")
        return int(row[0]) if row else 0

    def get_channel(self, channel_id: str) -> dict[str, Any] | None:
        return self.decode("channels", self._read_one("SELECT * FROM channels WHERE id = ?", (channel_id,)))

    def save_channel(self, channel: dict[str, Any]) -> None:
        now = utcnow()
        channel.setdefault("created_at", now)
        channel["updated_at"] = now
        self.upsert("channels", {"id": channel["id"]}, channel)

    # ── project ↔ channel eligibility ─────────────────────────────────────

    def list_project_channels(self, project_id: str) -> list[dict[str, Any]]:
        rows = self._read_all(
            """SELECT pc.*, c.name AS channel_name, c.category AS channel_category,
                      c.risk AS channel_risk, c.platform AS channel_platform
                 FROM project_channels pc JOIN channels c ON c.id = pc.channel_id
                WHERE pc.project_id = ? ORDER BY pc.fit_score DESC""",
            (project_id,),
        )
        return self.decode_many("project_channels", rows)

    def get_project_channel(self, project_id: str, channel_id: str) -> dict[str, Any] | None:
        return self.decode("project_channels", self._read_one(
            "SELECT * FROM project_channels WHERE project_id = ? AND channel_id = ?",
            (project_id, channel_id)))

    def save_project_channel(self, project_id: str, channel_id: str, values: dict[str, Any]) -> None:
        values = {**values, "project_id": project_id, "channel_id": channel_id, "updated_at": utcnow()}
        self.upsert("project_channels", {"project_id": project_id, "channel_id": channel_id}, values)

    def delete_project_channel(self, project_id: str, channel_id: str) -> None:
        self._write(
            "DELETE FROM project_channels WHERE project_id = ? AND channel_id = ?",
            (project_id, channel_id))

    # ── campaigns ─────────────────────────────────────────────────────────

    def list_campaigns(self, project_id: str | None = None) -> list[dict[str, Any]]:
        if project_id:
            rows = self._read_all(
                "SELECT * FROM campaigns WHERE project_id = ? ORDER BY created_at DESC", (project_id,))
        else:
            rows = self._read_all("SELECT * FROM campaigns ORDER BY created_at DESC")
        return self.decode_many("campaigns", rows)

    def get_campaign(self, campaign_id: str) -> dict[str, Any] | None:
        return self.decode("campaigns", self._read_one("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)))

    def save_campaign(self, campaign: dict[str, Any]) -> None:
        now = utcnow()
        campaign.setdefault("created_at", now)
        campaign["updated_at"] = now
        self.upsert("campaigns", {"id": campaign["id"]}, campaign)

    def campaign_references(self, campaign_id: str) -> dict[str, int]:
        """How many documents and publications still point at a campaign."""
        contents = self._read_one(
            "SELECT COUNT(*) AS n FROM contents WHERE campaign_id = ?", (campaign_id,))
        pubs = self._read_one(
            "SELECT COUNT(*) AS n FROM publications WHERE campaign_id = ?", (campaign_id,))
        return {"contents": int(contents["n"] if contents else 0),
                "publications": int(pubs["n"] if pubs else 0)}

    def delete_campaign(self, campaign_id: str) -> None:
        self._write("DELETE FROM campaign_channels WHERE campaign_id = ?", (campaign_id,))
        self._write("DELETE FROM campaigns WHERE id = ?", (campaign_id,))

    def set_campaign_channels(self, campaign_id: str, channel_ids: list[str], role: str = "primary") -> None:
        self._write("DELETE FROM campaign_channels WHERE campaign_id = ?", (campaign_id,))
        self._write_many(
            "INSERT OR REPLACE INTO campaign_channels (campaign_id, channel_id, role) VALUES (?, ?, ?)",
            [(campaign_id, cid, role) for cid in channel_ids],
        )

    def list_campaign_channels(self, campaign_id: str) -> list[dict[str, Any]]:
        rows = self._read_all(
            """SELECT cc.*, c.name AS channel_name FROM campaign_channels cc
                 JOIN channels c ON c.id = cc.channel_id WHERE cc.campaign_id = ?""",
            (campaign_id,))
        return [dict(r) for r in rows]

    # ── content ───────────────────────────────────────────────────────────

    def list_contents(self, project_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        where, params = [], []
        if project_id:
            where.append("project_id = ?")
            params.append(project_id)
        if status:
            where.append("status = ?")
            params.append(status)
        sql = "SELECT id, project_id, campaign_id, channel_id, title, kind, locale, status, " \
              "content_hash, legacy_hash, legacy_id, version, created_at, updated_at FROM contents"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY updated_at DESC"
        return [dict(r) for r in self._read_all(sql, tuple(params))]

    def get_content(self, content_id: str, *, with_blocks: bool = True) -> dict[str, Any] | None:
        if with_blocks:
            row = self._read_one("SELECT * FROM contents WHERE id = ?", (content_id,))
        else:
            row = self._read_one(
                "SELECT id, project_id, campaign_id, channel_id, title, kind, locale, status, "
                "content_hash, legacy_hash, legacy_id, version, created_at, updated_at "
                "FROM contents WHERE id = ?",
                (content_id,))
        return self.decode("contents", row)

    def save_content(self, content: dict[str, Any], *, author: str = "human", reason: str = "edit") -> None:
        """Write a content document AND append the version row in the same transaction.

        Every save is recoverable by construction: there is no code path that
        mutates ``contents`` without leaving a ``content_versions`` row behind.
        """
        now = utcnow()
        content.setdefault("created_at", now)
        content["updated_at"] = now
        payload = self.encode("contents", content)
        cols = list(payload)
        exists = self.get_content(content["id"], with_blocks=False)
        if exists:
            sets = ", ".join(f"{c} = ?" for c in cols if c != "id")
            self._write(
                f"UPDATE contents SET {sets} WHERE id = ?",
                tuple(payload[c] for c in cols if c != "id") + (content["id"],))
        else:
            self._write(
                f"INSERT INTO contents ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                tuple(payload[c] for c in cols))
        self._write(
            "INSERT OR REPLACE INTO content_versions "
            "(content_id, version, blocks, meta, hash, author, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (content["id"], content["version"], payload["blocks"], payload["meta"],
             content.get("content_hash", ""), author, reason, now),
        )

    def list_versions(self, content_id: str) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT version, hash, author, reason, created_at FROM content_versions "
            "WHERE content_id = ? ORDER BY version DESC", (content_id,))
        return [dict(r) for r in rows]

    def get_version(self, content_id: str, version: int) -> dict[str, Any] | None:
        return self.decode("content_versions", self._read_one(
            "SELECT * FROM content_versions WHERE content_id = ? AND version = ?",
            (content_id, version)))

    def find_content_by_legacy(self, legacy_id: str) -> dict[str, Any] | None:
        """Idempotency for imports: a package path is imported at most once."""
        return self.decode("contents", self._read_one(
            "SELECT * FROM contents WHERE legacy_id = ? LIMIT 1", (legacy_id,)))

    def hash_exists(self, content_hash: str, *, project_id: str) -> bool:
        row = self._read_one(
            "SELECT 1 FROM publications WHERE content_hash = ? AND project_id = ? LIMIT 1",
            (content_hash, project_id))
        return row is not None

    # ── identities ────────────────────────────────────────────────────────

    def list_identities(self, project_id: str | None = None) -> list[dict[str, Any]]:
        if project_id:
            rows = self._read_all(
                "SELECT * FROM identities WHERE project_id IS NULL OR project_id = ? ORDER BY label",
                (project_id,))
        else:
            rows = self._read_all("SELECT * FROM identities ORDER BY label")
        return self.decode_many("identities", rows)

    def get_identity(self, identity_id: str) -> dict[str, Any] | None:
        return self.decode("identities", self._read_one("SELECT * FROM identities WHERE id = ?", (identity_id,)))

    def save_identity(self, identity: dict[str, Any]) -> None:
        now = utcnow()
        identity.setdefault("created_at", now)
        identity["updated_at"] = now
        self.upsert("identities", {"id": identity["id"]}, identity)

    # ── publications ──────────────────────────────────────────────────────

    def list_publications(self, project_id: str | None = None,
                          status: str | None = None) -> list[dict[str, Any]]:
        where, params = [], []
        if project_id:
            where.append("p.project_id = ?")
            params.append(project_id)
        if status:
            where.append("p.status = ?")
            params.append(status)
        sql = """SELECT p.*, c.name AS channel_name, i.label AS identity_label
                   FROM publications p
                   LEFT JOIN channels c ON c.id = p.channel_id
                   LEFT JOIN identities i ON i.id = p.identity_id"""
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY p.updated_at DESC"
        return self.decode_many("publications", self._read_all(sql, tuple(params)))

    def get_publication(self, publication_id: str) -> dict[str, Any] | None:
        row = self._read_one(
            """SELECT p.*, c.name AS channel_name, i.label AS identity_label
                 FROM publications p
                 LEFT JOIN channels c ON c.id = p.channel_id
                 LEFT JOIN identities i ON i.id = p.identity_id
                WHERE p.id = ?""", (publication_id,))
        return self.decode("publications", row)

    def find_publication_by_idem(self, key: str) -> dict[str, Any] | None:
        return self.decode("publications", self._read_one(
            "SELECT * FROM publications WHERE idempotency_key = ?", (key,)))

    def save_publication(self, pub: dict[str, Any]) -> None:
        now = utcnow()
        pub.setdefault("created_at", now)
        pub["updated_at"] = now
        self.upsert("publications", {"id": pub["id"]},
                    {k: v for k, v in pub.items() if k in PUBLICATION_COLUMNS})

    def add_attempt(self, publication_id: str, step: str, status: str,
                    detail: str | None = None) -> int:
        now = utcnow()
        cur = self._write(
            "INSERT INTO publication_attempts (publication_id, step, status, detail, started_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (publication_id, step, status, detail, now))
        return int(cur.lastrowid or 0)

    def finish_attempt(self, attempt_id: int, status: str, detail: str | None = None) -> None:
        self._write(
            "UPDATE publication_attempts SET status = ?, detail = COALESCE(?, detail), finished_at = ? "
            "WHERE id = ?", (status, detail, utcnow(), attempt_id))

    def list_attempts(self, publication_id: str) -> list[dict[str, Any]]:
        rows = self._read_all(
            "SELECT * FROM publication_attempts WHERE publication_id = ? ORDER BY id", (publication_id,))
        return [dict(r) for r in rows]

    # ── approvals ─────────────────────────────────────────────────────────

    def save_approval(self, approval: dict[str, Any]) -> None:
        self.upsert("approvals", {"id": approval["id"]}, approval)

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        return self.decode("approvals", self._read_one(
            "SELECT * FROM approvals WHERE id = ?", (approval_id,)))

    def latest_approval(self, publication_id: str) -> dict[str, Any] | None:
        return self.decode("approvals", self._read_one(
            "SELECT * FROM approvals WHERE publication_id = ? ORDER BY approved_at DESC LIMIT 1",
            (publication_id,)))

    # ── analytics ─────────────────────────────────────────────────────────

    def add_event(self, event: dict[str, Any]) -> int:
        payload = self.encode("analytics_events", event)
        cols = list(payload)
        cur = self._write(
            f"INSERT INTO analytics_events ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            tuple(payload[c] for c in cols))
        return int(cur.lastrowid or 0)

    def analytics_summary(self, project_id: str) -> dict[str, Any]:
        rows = self._read_all(
            "SELECT kind, COUNT(*) AS n, SUM(value) AS total FROM analytics_events "
            "WHERE project_id = ? GROUP BY kind", (project_id,))
        return {r["kind"]: {"count": r["n"], "total": r["total"]} for r in rows}

    # ── research sources ──────────────────────────────────────────────────

    @staticmethod
    def source_id(channel_id: str, url: str, fetched_at: str) -> str:
        """One row per (channel, source, reading): re-importing the same reading is
        idempotent, a NEW verification appends instead of overwriting the last."""
        import hashlib

        digest = hashlib.sha256(f"{url}|{fetched_at}".encode("utf-8")).hexdigest()[:10]
        return f"src_{channel_id}_{digest}"

    def add_source(self, source: dict[str, Any]) -> None:
        self.upsert("research_sources", {"id": source["id"]}, source)

    def list_sources(self, channel_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._read_all(
            "SELECT * FROM research_sources WHERE channel_id = ? ORDER BY fetched_at DESC",
            (channel_id,))]

    # ── seed provenance ───────────────────────────────────────────────────

    def record_seed(self, run: dict[str, Any]) -> None:
        self.upsert("seed_runs", {"id": run["id"]}, run)

    def list_seeds(self) -> list[dict[str, Any]]:
        return self.decode_many("seed_runs", self._read_all(
            "SELECT * FROM seed_runs ORDER BY created_at DESC"))

    # ── settings (policy + app prefs live here, not in a file) ─────────────

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self._read_one("SELECT value FROM settings WHERE key = ?", (key,))
        if not row:
            return default
        try:
            return json.loads(row[0])
        except ValueError:
            return default

    def set_setting(self, key: str, value: Any) -> None:
        self.upsert("settings", {"key": key},
                    {"value": json.dumps(value, ensure_ascii=False, sort_keys=True),
                     "updated_at": utcnow()})


_store: DistributionStore | None = None


def get_store(db_path: Path | None = None) -> DistributionStore:
    """Return the process-wide store (or a new one pinned to ``db_path``)."""
    global _store
    if db_path is not None:
        return DistributionStore(db_path)
    if _store is None:
        _store = DistributionStore(default_db_path())
    return _store


def reset_store() -> None:
    """Drop the singleton (tests: point ``NAVIG_DATA_DIR`` at a temp dir first)."""
    global _store
    _store = None

