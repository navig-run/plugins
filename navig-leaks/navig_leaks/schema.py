"""Schema, indexes, triggers, FTS5 and migrations.

WHY THIS SHAPE
--------------
`occurrences` is the table that makes the whole thing honest. Cross-source dedupe must
never destroy the evidence that the same identity was seen in five different leaks —
that repetition is the intelligence ("this address appears in 7 breaches, newest
2024-11"). `records` is the deduplicated identity; `occurrences` is the trail.

`records` holds NO plaintext password. It holds a keyed digest plus the minimum class
metadata needed to answer "is this password in the corpus" and "was a hash exposed".
The container is encrypted at rest, so that is defence in depth rather than the only
layer.

FTS5 covers SOURCE METADATA ONLY (vendor, provenance, notes, original location). A
trigram index over every credential value is a searchable plaintext copy of the entire
breach wearing a different hat — and it costs more to maintain than the exact indexes
it would compete with. Benchmarks measuring that cost are in docs/BENCHMARKS.md.
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from .dbio import DB_ERRORS

if TYPE_CHECKING:
    from collections.abc import Iterable

SCHEMA_VERSION = 2

MIGRATIONS: dict[int, tuple[str, str]] = {}

DDL_V1 = r"""
-- ─────────────────────────────────────────────────────────────────────────────
-- Container metadata (search key, format, created_at). Encrypted at rest.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS meta (
    key        TEXT PRIMARY KEY,
    value      BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL,
    description TEXT NOT NULL
);

-- ─────────────────────────────────────────────────────────────────────────────
-- Sources: one row per physical artefact (file or archive member).
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sources (
    id                        INTEGER PRIMARY KEY,
    content_digest            BLOB    NOT NULL,
    original_location         TEXT    NOT NULL,
    logical_archive_id        INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    member_path               TEXT,
    size_raw                  INTEGER NOT NULL DEFAULT 0,
    size_compressed           INTEGER,
    source_type               TEXT    NOT NULL DEFAULT 'unknown',
    country_hint              TEXT,
    language                  TEXT,
    vendor                    TEXT,
    date_leaked               TEXT,
    provenance                TEXT,
    classification_confidence REAL    NOT NULL DEFAULT 0.0,
    ingest_status             TEXT    NOT NULL DEFAULT 'pending'
                              CHECK (ingest_status IN
                                ('pending','running','completed','failed','skipped','partial')),
    imported_at               TEXT,
    notes                     TEXT,
    record_count              INTEGER NOT NULL DEFAULT 0,
    UNIQUE (content_digest, member_path)
);
CREATE INDEX IF NOT EXISTS idx_sources_status ON sources(ingest_status);
CREATE INDEX IF NOT EXISTS idx_sources_type   ON sources(source_type);
CREATE INDEX IF NOT EXISTS idx_sources_archive ON sources(logical_archive_id);

-- ─────────────────────────────────────────────────────────────────────────────
-- Domains
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS domains (
    id           INTEGER PRIMARY KEY,
    domain       TEXT NOT NULL UNIQUE,
    tld          TEXT,
    country_hint TEXT
);
CREATE INDEX IF NOT EXISTS idx_domains_domain ON domains(domain);

-- ─────────────────────────────────────────────────────────────────────────────
-- Records: deduplicated identities. Keyed digests only — no bare hashes.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS records (
    id                  INTEGER PRIMARY KEY,
    identity_kind       TEXT    NOT NULL
                        CHECK (identity_kind IN ('email','username','phone','other')),
    identity_key        BLOB    NOT NULL,          -- HMAC-SHA256[:16], indexed
    identity_digest     BLOB    NOT NULL UNIQUE,   -- HMAC-SHA256, full, equality
    normalized_value    TEXT,                      -- protected; encrypted by the container
    domain_id           INTEGER REFERENCES domains(id) ON DELETE SET NULL,
    password_key        BLOB,                      -- HMAC-SHA256[:16] of byte-exact password
    password_digest     BLOB,                      -- full HMAC, equality check
    password_len        INTEGER,
    password_class      TEXT,                      -- plaintext|md5|sha1|sha256|bcrypt|ntlm|unknown
    first_seen          TEXT,
    last_seen           TEXT,
    source_count        INTEGER NOT NULL DEFAULT 0,
    record_classification TEXT,
    confidence          REAL    NOT NULL DEFAULT 0.0,
    evidence            BLOB,                      -- zstd(raw line), first occurrence only
    evidence_digest     BLOB,
    created_at          TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_records_key      ON records(identity_key);
CREATE INDEX IF NOT EXISTS idx_records_domain   ON records(domain_id);
CREATE INDEX IF NOT EXISTS idx_records_pwkey    ON records(password_key);
CREATE INDEX IF NOT EXISTS idx_records_firstseen ON records(first_seen);
CREATE INDEX IF NOT EXISTS idx_records_kind     ON records(identity_kind);

-- ─────────────────────────────────────────────────────────────────────────────
-- Occurrences: MANDATORY. Where each observation was actually seen.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS occurrences (
    id                        INTEGER PRIMARY KEY,
    record_id                 INTEGER NOT NULL REFERENCES records(id) ON DELETE CASCADE,
    source_id                 INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    member_path               TEXT,
    line_or_row               INTEGER NOT NULL,
    job_id                    INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    source_specific_metadata  TEXT,
    observed_at               TEXT    NOT NULL,
    UNIQUE (record_id, source_id, member_path, line_or_row)
);
CREATE INDEX IF NOT EXISTS idx_occ_record        ON occurrences(record_id);
CREATE INDEX IF NOT EXISTS idx_occ_source        ON occurrences(source_id);
CREATE INDEX IF NOT EXISTS idx_occ_source_record ON occurrences(source_id, record_id);

-- Counter maintenance lives in the database, not in Python: a resumed or replayed
-- import inserts the same occurrence again (OR IGNORE) and the counters must not drift.
-- `source_count` counts DISTINCT sources, so it moves only on the first occurrence for
-- a (record, source) pair.
CREATE TRIGGER IF NOT EXISTS occ_ai AFTER INSERT ON occurrences BEGIN
    UPDATE records
       SET source_count = source_count +
             (CASE WHEN (SELECT COUNT(*) FROM occurrences
                          WHERE record_id = new.record_id
                            AND source_id = new.source_id) = 1
                   THEN 1 ELSE 0 END),
           first_seen = CASE
                 WHEN first_seen IS NULL THEN new.observed_at
                 WHEN new.observed_at IS NOT NULL AND new.observed_at < first_seen
                 THEN new.observed_at ELSE first_seen END,
           last_seen  = CASE
                 WHEN new.observed_at IS NULL THEN last_seen
                 WHEN last_seen IS NULL THEN new.observed_at
                 WHEN new.observed_at > last_seen THEN new.observed_at
                 ELSE last_seen END
     WHERE id = new.record_id;
END;

-- ─────────────────────────────────────────────────────────────────────────────
-- Attributes: extensible per-record fields (name, phone, iban, …).
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS attributes (
    id           INTEGER PRIMARY KEY,
    record_id    INTEGER NOT NULL REFERENCES records(id) ON DELETE CASCADE,
    key          TEXT    NOT NULL,
    value        TEXT,
    value_digest BLOB,
    UNIQUE (record_id, key, value)
);
CREATE INDEX IF NOT EXISTS idx_attr_record ON attributes(record_id);
CREATE INDEX IF NOT EXISTS idx_attr_key    ON attributes(key);
CREATE INDEX IF NOT EXISTS idx_attr_digest ON attributes(value_digest);

-- ─────────────────────────────────────────────────────────────────────────────
-- Jobs + checkpoints: durable resume state.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS jobs (
    id                INTEGER PRIMARY KEY,
    path              TEXT    NOT NULL,
    byte_offset       INTEGER NOT NULL DEFAULT 0,
    line_number       INTEGER NOT NULL DEFAULT 0,
    records_committed INTEGER NOT NULL DEFAULT 0,
    duplicates        INTEGER NOT NULL DEFAULT 0,
    rejected          INTEGER NOT NULL DEFAULT 0,
    status            TEXT    NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending','running','paused','completed','failed','cancelled')),
    error_reason      TEXT,
    source_id         INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    args_json         TEXT,
    started_at        TEXT,
    updated_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_path   ON jobs(path);

CREATE TABLE IF NOT EXISTS checkpoints (
    id                INTEGER PRIMARY KEY,
    job_id            INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    offset            INTEGER NOT NULL,
    line_number       INTEGER NOT NULL DEFAULT 0,
    records_committed INTEGER NOT NULL DEFAULT 0,
    committed_at      TEXT    NOT NULL,
    digest            BLOB
);
CREATE INDEX IF NOT EXISTS idx_checkpoints_job ON checkpoints(job_id, offset);

-- ─────────────────────────────────────────────────────────────────────────────
-- Classification rules + taxonomy + tags
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS classification_rules (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    pattern         TEXT NOT NULL,
    priority        INTEGER NOT NULL DEFAULT 0,
    extraction_rules TEXT NOT NULL DEFAULT '{}',
    leak_type       TEXT,
    source_category TEXT,
    evidence        TEXT,
    enabled         INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS taxonomy (
    kind  TEXT NOT NULL CHECK (kind IN ('leak_type','source_category','data_class')),
    code  TEXT NOT NULL,
    label TEXT NOT NULL,
    PRIMARY KEY (kind, code)
);

CREATE TABLE IF NOT EXISTS tags (
    id         INTEGER PRIMARY KEY,
    source_id  INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    tag        TEXT    NOT NULL,
    manual     INTEGER NOT NULL DEFAULT 1,
    created_at TEXT    NOT NULL,
    UNIQUE (source_id, tag)
);
CREATE INDEX IF NOT EXISTS idx_tags_tag ON tags(tag);

-- ─────────────────────────────────────────────────────────────────────────────
-- Findings: exposure results with severity and an evidence reference.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS findings (
    id            INTEGER PRIMARY KEY,
    scope_kind    TEXT NOT NULL,          -- domain | email | username | corpus
    scope_value   TEXT NOT NULL,
    severity      TEXT NOT NULL CHECK (severity IN ('critical','high','medium','low','info')),
    title         TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_findings_scope ON findings(scope_kind, scope_value);

-- ─────────────────────────────────────────────────────────────────────────────
-- Audit: keyed query fingerprint, never the query text, never a returned secret.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS audit (
    id                INTEGER PRIMARY KEY,
    query_fingerprint BLOB    NOT NULL,
    action            TEXT    NOT NULL,
    timestamp         TEXT    NOT NULL,
    result_count      INTEGER NOT NULL DEFAULT 0,
    actor             TEXT,
    detail            TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(timestamp);

-- ─────────────────────────────────────────────────────────────────────────────
-- Bloom shards (L4). Encrypted by the container like everything else; a positive
-- hit is always confirmed against `records`, so bloom is never the source of truth.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bloom_shards (
    shard      INTEGER PRIMARY KEY,
    bits       BLOB    NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    bit_count  INTEGER NOT NULL,
    hashes     INTEGER NOT NULL DEFAULT 7
);

-- ─────────────────────────────────────────────────────────────────────────────
-- FTS5 over NON-SECRET source metadata only.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE VIRTUAL TABLE IF NOT EXISTS sources_fts USING fts5(
    original_location,
    vendor,
    provenance,
    notes,
    content='sources',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS sources_ai AFTER INSERT ON sources BEGIN
    INSERT INTO sources_fts(rowid, original_location, vendor, provenance, notes)
    VALUES (new.id, new.original_location, new.vendor, new.provenance, new.notes);
END;
CREATE TRIGGER IF NOT EXISTS sources_ad AFTER DELETE ON sources BEGIN
    INSERT INTO sources_fts(sources_fts, rowid, original_location, vendor, provenance, notes)
    VALUES ('delete', old.id, old.original_location, old.vendor, old.provenance, old.notes);
END;
CREATE TRIGGER IF NOT EXISTS sources_au AFTER UPDATE ON sources BEGIN
    INSERT INTO sources_fts(sources_fts, rowid, original_location, vendor, provenance, notes)
    VALUES ('delete', old.id, old.original_location, old.vendor, old.provenance, old.notes);
    INSERT INTO sources_fts(rowid, original_location, vendor, provenance, notes)
    VALUES (new.id, new.original_location, new.vendor, new.provenance, new.notes);
END;
"""

# ─────────────────────────────────────────────────────────────────────────────
# v2 — compact storage + searchable source tokens.
#
# WHY THIS IS A MIGRATION AND NOT A REWRITE: every change here removes bytes or turns a
# scan into a seek, and each one is measurable (docs/BENCHMARKS.md). Applied in order on
# a fresh container it is a no-op rebuild; applied to a v1 container it preserves data.
#
#   occurrences → WITHOUT ROWID
#       The surrogate `id` duplicated the primary key on disk, and every row carried a
#       JSON blob (`source_specific_metadata`) that no query ever read. Dropping both plus
#       the redundant rowid index is the single largest storage saving in this schema.
#
#   records.evidence_digest → dropped
#       32 bytes per record duplicating a digest of a blob we already store. `verify`
#       hashes the blob when it needs to compare.
#
#   records(normalized_value) index → added
#       `username:ali*` and `email:a*` were full scans. With this index they are a
#       prefix range seek.
#
#   source_tokens → added
#       `source:combo_part00` was a LIKE over every occurrence (1.3 s at 1M rows). A
#       token table turned it into an index seek.
# ─────────────────────────────────────────────────────────────────────────────

DDL_V2 = r"""
CREATE TABLE IF NOT EXISTS occurrences_v2 (
    record_id    INTEGER NOT NULL REFERENCES records(id) ON DELETE CASCADE,
    source_id    INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    member_path  TEXT    NOT NULL DEFAULT '',
    line_or_row  INTEGER NOT NULL,
    job_id       INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    observed_at  TEXT    NOT NULL,
    PRIMARY KEY (record_id, source_id, member_path, line_or_row)
) WITHOUT ROWID;

INSERT OR IGNORE INTO occurrences_v2
    (record_id, source_id, member_path, line_or_row, job_id, observed_at)
SELECT record_id, source_id, COALESCE(member_path, ''), line_or_row, job_id, observed_at
  FROM occurrences;

DROP TABLE occurrences;
ALTER TABLE occurrences_v2 RENAME TO occurrences;

CREATE INDEX IF NOT EXISTS idx_occ_source        ON occurrences(source_id);
CREATE INDEX IF NOT EXISTS idx_occ_source_record ON occurrences(source_id, record_id);
-- The duplicate check a resumed import performs: "which of these lines are already in?"
CREATE INDEX IF NOT EXISTS idx_occ_line          ON occurrences(source_id, member_path, line_or_row);

CREATE TRIGGER IF NOT EXISTS occ_ai AFTER INSERT ON occurrences BEGIN
    UPDATE records
       SET source_count = source_count +
             (CASE WHEN (SELECT COUNT(*) FROM occurrences
                          WHERE record_id = new.record_id
                            AND source_id = new.source_id) = 1
                   THEN 1 ELSE 0 END),
           first_seen = CASE
                 WHEN first_seen IS NULL THEN new.observed_at
                 WHEN new.observed_at IS NOT NULL AND new.observed_at < first_seen
                 THEN new.observed_at ELSE first_seen END,
           last_seen  = CASE
                 WHEN new.observed_at IS NULL THEN last_seen
                 WHEN last_seen IS NULL THEN new.observed_at
                 WHEN new.observed_at > last_seen THEN new.observed_at
                 ELSE last_seen END
     WHERE id = new.record_id;
END;

ALTER TABLE records DROP COLUMN evidence_digest;

CREATE INDEX IF NOT EXISTS idx_records_norm ON records(normalized_value);

-- Domain scoping (exposure --domain, check --domain) walked the table for the timeline
-- and the counts. This covering index makes both index-only.
CREATE INDEX IF NOT EXISTS idx_records_domain_last ON records(domain_id, last_seen);

-- MEASURED AND REJECTED: `CREATE INDEX idx_records_seen ON records(last_seen DESC, id DESC)`
-- cut a broad `source:` search from 1.04 s to 0.71 s and cost **79 bytes per record**
-- (+12 % container size, ~55 GB at 700M rows). That is the wrong trade for one query
-- shape; the ordering sort is documented as a known cost instead (docs/LIMITS.md #3).

-- These two were created "because a column existed". Nothing queries `first_seen` alone
-- (ordering and windows use `last_seen`), and `identity_kind` is only ever filtered
-- together with `normalized_value` (which has its own index). Every dead index is
-- ~30 bytes of every record, forever.
DROP INDEX IF EXISTS idx_records_kind;
DROP INDEX IF EXISTS idx_records_firstseen;
-- The 16-byte identity_key index duplicates what the UNIQUE digest index already answers:
-- every lookup binds both, so the planner uses the digest. ~20 bytes off every record.
DROP INDEX IF EXISTS idx_records_key;

CREATE TABLE IF NOT EXISTS source_tokens (
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    token     TEXT    NOT NULL,
    PRIMARY KEY (source_id, token)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_source_tokens_token ON source_tokens(token);

INSERT OR IGNORE INTO source_tokens(source_id, token)
SELECT id, lower(original_location) FROM sources WHERE original_location IS NOT NULL;
"""

# ── seed data ───────────────────────────────────────────────────────────────

SEED_TAXONOMY: tuple[tuple[str, str, str], ...] = (
    ("leak_type", "combolist", "Combolist (email:password pairs)"),
    ("leak_type", "stealer_log", "Stealer log (per-host credential capture)"),
    ("leak_type", "sql_dump", "Database dump"),
    ("leak_type", "hash_dump", "Password hash dump"),
    ("leak_type", "email_list", "Email/identity list"),
    ("leak_type", "config_dump", "Configuration or credential file"),
    ("leak_type", "account_dump", "Account records"),
    ("leak_type", "mixed", "Mixed / multi-shape dataset"),
    ("source_category", "chat_apps", "Chat applications"),
    ("source_category", "forum", "Forum"),
    ("source_category", "paste", "Paste site"),
    ("source_category", "darkweb", "Dark web"),
    ("source_category", "database", "Direct database leak"),
    ("source_category", "stealer", "Infostealer malware"),
    ("source_category", "unknown", "Unknown"),
    ("data_class", "email", "Email address"),
    ("data_class", "username", "Username"),
    ("data_class", "password", "Password"),
    ("data_class", "password_hash", "Password hash"),
    ("data_class", "phone", "Phone number"),
    ("data_class", "name", "Full name"),
    ("data_class", "address", "Postal address"),
    ("data_class", "dob", "Date of birth"),
    ("data_class", "passport", "Passport"),
    ("data_class", "national_id", "National ID"),
    ("data_class", "tax_id", "Tax ID"),
    ("data_class", "iban", "Bank account (IBAN)"),
    ("data_class", "card_bin", "Card BIN"),
    ("data_class", "ip", "IP address"),
    ("data_class", "vin", "Vehicle VIN"),
    ("data_class", "medical", "Medical data"),
    ("data_class", "employment", "Employment data"),
    ("data_class", "education", "Education data"),
    ("data_class", "social_profile", "Social profile"),
    ("data_class", "url", "Site URL"),
)

# Filename/path inference rules, carried forward from the legacy extractor's templates
# and rebuilt around EVIDENCE: each rule names what it observed, and the additive
# confidence in classify.py is capped and reported.
SEED_RULES: tuple[dict[str, object], ...] = (
    {
        "name": "combolist",
        "pattern": r"(?i)(combo|combolist|combo[-_ ]?list|user[-_ ]?pass|mail[-_ ]?pass)",
        "priority": 100,
        "extraction_rules": "{}",
        "leak_type": "combolist",
        "source_category": "unknown",
        "evidence": "filename names a combolist",
    },
    {
        "name": "db_dump",
        "pattern": r"(?i)(dump|database|db[-_ ]?(dump|export)|mysqldump|\.sql$)",
        "priority": 90,
        "extraction_rules": "{}",
        "leak_type": "sql_dump",
        "source_category": "database",
        "evidence": "filename or extension names a database dump",
    },
    {
        "name": "stealer",
        "pattern": r"(?i)(stealer|redline|racoon|vidar|agent[-_ ]?tesla|lumma|meta[-_ ]?stealer)",
        "priority": 95,
        "extraction_rules": "{}",
        "leak_type": "stealer_log",
        "source_category": "stealer",
        "evidence": "filename names an infostealer family",
    },
    {
        "name": "hash_dump",
        "pattern": r"(?i)(hash|hashes|ntlm|md5|sha1|bcrypt|leakcheck|dehashed)",
        "priority": 80,
        "extraction_rules": "{}",
        "leak_type": "hash_dump",
        "source_category": "unknown",
        "evidence": "filename names password hashes",
    },
    {
        "name": "telegram_source",
        "pattern": r"(?i)(@[a-z0-9_]{4,}|telegram|t\.me|tg[-_ ]?channel)",
        "priority": 85,
        "extraction_rules": "{}",
        "leak_type": None,
        "source_category": "chat_apps",
        "evidence": "filename or path names a Telegram channel",
    },
    {
        "name": "iso_date",
        "pattern": r"(?P<date>(?:19|20)\d{2}[-_.](?:0?[1-9]|1[0-2])(?:[-_.](?:0?[1-9]|[12]\d|3[01]))?)",
        "priority": 60,
        "extraction_rules": '{"date_leaked": "$date"}',
        "leak_type": None,
        "source_category": None,
        "evidence": "path carries an ISO-like date",
    },
    {
        "name": "year_only",
        "pattern": r"(?<!\d)(?P<date>(?:19|20)\d{2})(?!\d)",
        "priority": 40,
        "extraction_rules": '{"date_leaked": "$date"}',
        "leak_type": None,
        "source_category": None,
        "evidence": "path carries a four-digit year",
    },
)


# ── migration runner ────────────────────────────────────────────────────────


class SchemaTooNew(RuntimeError):
    """The container was written by a newer NAVIG LEAKS; refuse rather than corrupt it."""


def schema_version(con: sqlite3.Connection) -> int:
    try:
        row = con.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    except DB_ERRORS:
        return 0
    return int(row[0] or 0) if row else 0


def apply_migrations(con: sqlite3.Connection, *, now: str) -> int:
    """Apply every migration the container has not seen, in order. Idempotent.

    Each version is its own row in `schema_migrations`, so an operator can see exactly
    which shape a container is in rather than a single opaque number.
    """
    found = schema_version(con)
    if found > SCHEMA_VERSION:
        raise SchemaTooNew(
            f"container schema v{found} is newer than this build (v{SCHEMA_VERSION}); "
            "upgrade NAVIG LEAKS instead of downgrading the container"
        )
    if found == SCHEMA_VERSION:
        return found

    for version in range(found + 1, SCHEMA_VERSION + 1):
        description, ddl = MIGRATIONS[version]
        with con:  # one transaction: a version is applied and recorded, or not there at all
            con.executescript("BEGIN;\n" + ddl)
            if version == 1:
                seed_taxonomy(con)
                seed_rules(con)
            con.execute(
                "INSERT OR REPLACE INTO schema_migrations(version, applied_at, description)"
                " VALUES (?,?,?)",
                (version, now, description),
            )
    return SCHEMA_VERSION


def seed_taxonomy(con: sqlite3.Connection) -> None:
    con.executemany(
        "INSERT OR IGNORE INTO taxonomy(kind, code, label) VALUES (?,?,?)",
        SEED_TAXONOMY,
    )


def seed_rules(con: sqlite3.Connection) -> None:
    for rule in SEED_RULES:
        con.execute(
            "INSERT OR IGNORE INTO classification_rules"
            "(name, pattern, priority, extraction_rules, leak_type, source_category, evidence, enabled)"
            " VALUES (?,?,?,?,?,?,?,1)",
            (
                rule["name"],
                rule["pattern"],
                rule["priority"],
                rule["extraction_rules"],
                rule["leak_type"],
                rule["source_category"],
                rule["evidence"],
            ),
        )


def table_names(con: sqlite3.Connection) -> list[str]:
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def required_tables() -> list[str]:
    return [
        "meta", "schema_migrations", "sources", "domains", "records", "occurrences",
        "attributes", "jobs", "checkpoints", "classification_rules", "taxonomy",
        "tags", "findings", "audit", "bloom_shards", "sources_fts", "source_tokens",
    ]


MIGRATIONS.update({
    1: ("initial breach intelligence schema", DDL_V1),
    2: ("compact storage: WITHOUT ROWID occurrences, source tokens, prefix index", DDL_V2),
})


def missing_tables(con: sqlite3.Connection) -> Iterable[str]:
    present = set(table_names(con))
    return [t for t in required_tables() if t not in present]
