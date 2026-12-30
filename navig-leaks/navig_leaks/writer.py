"""The single writer — and the bulk path that makes 700M rows possible.

WHY BULK, NOT ROW-BY-ROW
------------------------
The first version issued ~4 SQL statements per row (a record upsert, an occurrence insert,
a domain lookup, an attribute insert): 120 042 statements for 30 000 rows, 1.8 s of a
5.1 s import. Statements per row is the cost that decides whether a 41 GB corpus takes a
night or a week, so the writer now buffers a batch and commits it with a handful of
`executemany` calls:

    INSERT OR IGNORE records (batch) → SELECT id,digest WHERE digest IN (batch)
    → SELECT existing lines for (source, member) → INSERT OR IGNORE occurrences (batch)
    → INSERT OR IGNORE attributes (batch)

That is ~5 statements per 20 000-row batch instead of 80 000.

WHY THE DUPLICATE CHECK IS A QUERY, NOT `rowcount`
--------------------------------------------------
`INSERT OR IGNORE` reports "1 ignored" without saying which row, and `total_changes` also
counts the counter trigger's UPDATE, so neither can be used to count duplicates. One line
of a source produces exactly one occurrence, so the exact duplicate set is
"lines that already exist for this (source, member)" — one indexed query per batch, using
`idx_occ_line`.

WHY ONE WRITER THREAD
---------------------
SQLite has one write lock. Eight connections do not go faster; they queue and produce
`database is locked`. The measured parse-worker curve is in docs/BENCHMARKS.md.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from . import classify, crypto, normalize
from .dbio import DB_ERRORS

if TYPE_CHECKING:
    from .container import Container
    from .parse import ParsedRow

try:  # zstd is a declared dependency; the fallback keeps the writer usable without it
    import zstandard as zstd
except Exception:  # pragma: no cover
    zstd = None  # type: ignore[assignment]

# SQLite's default parameter cap is 32766; stay well under it so one IN () never fails.
_CHUNK = 400
_TOKEN_SPLIT = re.compile(r"[^0-9a-zа-яё]+", re.IGNORECASE)
_MAX_TOKENS = 40


@dataclass(slots=True)
class WriteStats:
    accepted: int = 0
    duplicates: int = 0
    rejected: int = 0
    new_records: int = 0
    attributes: int = 0
    data_classes: set[str] = field(default_factory=set)

    def merge(self, other: WriteStats) -> None:
        self.accepted += other.accepted
        self.duplicates += other.duplicates
        self.rejected += other.rejected
        self.new_records += other.new_records
        self.attributes += other.attributes
        self.data_classes |= other.data_classes


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _chunks(items: list[Any], size: int = _CHUNK):
    for start in range(0, len(items), size):
        yield items[start: start + size]


class BatchWriter:
    """Buffered writer bound to one (source, job, member) for the length of one stream."""

    def __init__(
        self,
        container: Container,
        *,
        source_id: int,
        job_id: int | None,
        member_path: str | None,
        batch_size: int = 20_000,
        keep_evidence: bool = True,
        observed_at: str | None = None,
        max_cache: int = 250_000,
        max_buffer_bytes: int = 96 * 1024 * 1024,
    ) -> None:
        self.container = container
        self.search_key = container.search_key
        self.source_id = source_id
        self.job_id = job_id
        self.member_path = member_path or ""
        self.batch_size = max(1, batch_size)
        self.keep_evidence = keep_evidence
        self.observed_at = observed_at or _now()
        self.stats = WriteStats()
        self._max_cache = max_cache
        self._max_buffer_bytes = max_buffer_bytes
        self._buffer_bytes = 0
        self._cache: dict[bytes, int] = {}
        self._domain_cache: dict[str, int] = {}
        self._records: list[tuple[Any, ...]] = []
        self._pending: list[tuple[bytes, int, dict[str, str]]] = []
        self._evidence_codec = (
            zstd.ZstdCompressor(level=6).compress if zstd is not None else None
        )
        self._con = container.con
        self._con.execute("BEGIN IMMEDIATE")

    # ── core ──────────────────────────────────────────────────────────────

    def add(self, row: ParsedRow) -> None:
        split = normalize.split_identity(row.identity)
        if split is None:
            if not row.password_hash:
                self.stats.rejected += 1
                self._tick(0)
                return
            # A bare hash with no identity is still an identity of its own: keying it on
            # the hash keeps one record per hash instead of collapsing a whole hash dump
            # into a single placeholder row.
            kind, normalized = "other", "hash:" + row.password_hash
        else:
            kind, normalized = split

        identity_key, identity_digest = crypto.identity_keys(self.search_key, kind, normalized)

        password_key = password_digest = None
        password_len = None
        password_class = None
        password_value = row.password or row.password_hash or None
        if password_value is not None:
            password_key, password_digest = crypto.password_keys(self.search_key, password_value)
            password_len = len(password_value)
            if row.password_hash and not row.password:
                algo, confidence = classify.detect_hash_format(password_value)
                password_class = algo if algo and confidence >= 0.6 else "unknown"
            else:
                password_class = "plaintext"

        domain_id = None
        domain_value = None
        if row.domain:
            parsed = normalize.normalize_domain(row.domain)
            if parsed:
                domain_value = parsed[0]
                domain_id = self._domain_id(*parsed)
        if domain_id is None and kind == "email":
            _, _, email_domain = normalized.partition("@")
            parsed = normalize.normalize_domain(email_domain)
            if parsed:
                domain_value = parsed[0]
                domain_id = self._domain_id(*parsed)

        evidence = self._evidence(row.raw)
        classes = classify.data_classes(
            email=normalized if kind == "email" else None,
            username=normalized if kind == "username" else None,
            password=row.password,
            password_hash=row.password_hash,
            domain=domain_value,
            attrs=row.attrs,
        )
        self.stats.data_classes.update(classes)

        if identity_digest not in self._cache:
            self._records.append((
                identity_digest, kind, identity_key,
                normalized if kind != "other" else None, domain_id,
                password_key, password_digest, password_len, password_class,
                "credential" if password_digest is not None else "identity",
                0.9 if kind in {"email", "username"} else 0.6,
                evidence, self.observed_at,
            ))
        self._pending.append((identity_digest, int(row.line_no), row.attrs))
        self._tick(len(evidence or b"") + len(normalized) + 256)

    def _tick(self, cost: int) -> None:
        self._buffer_bytes += cost
        if len(self._pending) >= self.batch_size:
            self.flush()
        elif self._buffer_bytes >= self._max_buffer_bytes:
            # A hard memory bound: `batch_size` caps ROWS, this caps BYTES, so a corpus of
            # very long lines (config dumps, JSON blobs) cannot blow past the budget.
            self.flush()

    # ── internals ─────────────────────────────────────────────────────────

    def _evidence(self, raw: str | None) -> bytes | None:
        if not self.keep_evidence or not raw:
            return None
        payload = raw.encode("utf-8", "surrogatepass")
        if self._evidence_codec is not None and len(payload) > 96:
            try:
                return self._evidence_codec(payload)
            except Exception:  # pragma: no cover - compression failure is non-fatal
                return payload
        return payload

    def _domain_id(self, domain: str, tld: str | None) -> int:
        cached = self._domain_cache.get(domain)
        if cached is not None:
            return cached
        row = self._con.execute("SELECT id FROM domains WHERE domain=?", (domain,)).fetchone()
        if row:
            domain_id = int(row[0])
        else:
            cur = self._con.execute("INSERT INTO domains(domain, tld) VALUES (?,?)", (domain, tld))
            domain_id = int(cur.lastrowid)
        self._domain_cache[domain] = domain_id
        return domain_id

    def _resolve_ids(self, digests: list[bytes]) -> dict[bytes, int]:
        id_map: dict[bytes, int] = {}
        missing: list[bytes] = []
        for digest in digests:
            cached = self._cache.get(digest)
            if cached is None:
                missing.append(digest)
            else:
                id_map[digest] = cached
        for chunk in _chunks(missing):
            placeholders = ",".join("?" for _ in chunk)
            rows = self._con.execute(
                "SELECT identity_digest, id FROM records WHERE identity_digest IN"
                f" ({placeholders})",
                chunk,
            ).fetchall()
            for digest, record_id in rows:
                key = bytes(digest)
                id_map[key] = int(record_id)
                self._cache[key] = int(record_id)
        if len(self._cache) > self._max_cache:
            # A hard bound: the cache is an optimisation, never a memory leak.
            self._cache.clear()
            self._cache.update(id_map)
        return id_map

    def flush(self) -> None:
        """Write the buffered batch. Idempotent; safe to call at any size."""
        if not self._pending:
            self._records.clear()
            self._buffer_bytes = 0
            return
        con = self._con
        pending, self._pending = self._pending, []
        records, self._records = self._records, []
        self._buffer_bytes = 0

        if records:
            before = con.total_changes
            con.executemany(
                "INSERT OR IGNORE INTO records(identity_kind, identity_key, identity_digest,"
                " normalized_value, domain_id, password_key, password_digest, password_len,"
                " password_class, record_classification, confidence, evidence, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(r[1], r[2], r[0], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[11], r[12])
                 for r in records],
            )
            self.stats.new_records += con.total_changes - before

        id_map = self._resolve_ids(list({digest for digest, _line, _attrs in pending}))

        # Exact duplicate set: lines already present for this (source, member).
        lines = [line for _digest, line, _attrs in pending]
        existing: set[int] = set()
        for chunk in _chunks(lines):
            placeholders = ",".join("?" for _ in chunk)
            rows = con.execute(
                "SELECT line_or_row FROM occurrences WHERE source_id=? AND member_path=?"
                f" AND line_or_row IN ({placeholders})",
                [self.source_id, self.member_path, *chunk],
            ).fetchall()
            existing.update(int(row[0]) for row in rows)

        occurrences: list[tuple[Any, ...]] = []
        attributes: list[tuple[Any, ...]] = []
        for digest, line, attrs in pending:
            record_id = id_map.get(digest)
            if record_id is None:
                self.stats.rejected += 1
                continue
            if line in existing:
                self.stats.duplicates += 1
                continue
            occurrences.append(
                (record_id, self.source_id, self.member_path, line, self.job_id, self.observed_at)
            )
            if attrs:
                for key, value in attrs.items():
                    if value:
                        attributes.append(
                            (record_id, key[:64], value[:2048],
                             crypto.sha256_bytes(value.encode("utf-8", "surrogatepass")))
                        )

        if occurrences:
            con.executemany(
                "INSERT OR IGNORE INTO occurrences"
                "(record_id, source_id, member_path, line_or_row, job_id, observed_at)"
                " VALUES (?,?,?,?,?,?)",
                occurrences,
            )
            self.stats.accepted += len(occurrences)

        if attributes:
            before = con.total_changes
            con.executemany(
                "INSERT OR IGNORE INTO attributes(record_id, key, value, value_digest)"
                " VALUES (?,?,?,?)",
                attributes,
            )
            self.stats.attributes += con.total_changes - before

    # ── transaction control ───────────────────────────────────────────────

    def commit(self) -> None:
        self.flush()
        self._con.execute("COMMIT")
        self._con.execute("BEGIN IMMEDIATE")

    def finish(self) -> WriteStats:
        try:
            self.flush()
            self._con.execute("COMMIT")
        except DB_ERRORS:
            self._con.execute("ROLLBACK")
            raise
        return self.stats

    def abort(self) -> None:
        self._pending.clear()
        self._records.clear()
        try:
            self._con.execute("ROLLBACK")
        except DB_ERRORS:
            pass


# ── source and job bookkeeping ──────────────────────────────────────────────


def _tokens(text: str) -> list[str]:
    """Searchable tokens for `source:` queries — lowercased path/name fragments."""
    seen: list[str] = []
    for token in _TOKEN_SPLIT.split(text.lower()):
        token = token.strip()
        if len(token) >= 2 and token not in seen:
            seen.append(token)
        if len(seen) >= _MAX_TOKENS:
            break
    return seen


def upsert_source(
    container: Container,
    *,
    content_digest: bytes,
    original_location: str,
    member_path: str | None,
    size_raw: int,
    size_compressed: int | None,
    classification: classify.SourceClassification,
    logical_archive_id: int | None = None,
    language: str | None = None,
) -> int:
    con = container.con
    member_key = member_path or ""
    row = con.execute(
        "SELECT id FROM sources WHERE content_digest=? AND member_path=?",
        (content_digest, member_key),
    ).fetchone()
    if row:
        return int(row[0])
    cur = con.execute(
        "INSERT INTO sources(content_digest, original_location, logical_archive_id, member_path,"
        " size_raw, size_compressed, source_type, country_hint, language, vendor, date_leaked,"
        " provenance, classification_confidence, ingest_status, imported_at, notes)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'running',?,?)",
        (
            content_digest, original_location, logical_archive_id, member_key,
            size_raw, size_compressed, classification.leak_type,
            classification.country_hint, language or classification.language,
            classification.vendor, classification.date_leaked, classification.provenance,
            classification.confidence, _now(),
            __import__("json").dumps(classification.evidence, ensure_ascii=False),
        ),
    )
    source_id = int(cur.lastrowid)
    tokens = _tokens(f"{original_location} {member_key}")
    if tokens:
        con.executemany(
            "INSERT OR IGNORE INTO source_tokens(source_id, token) VALUES (?,?)",
            [(source_id, token) for token in tokens],
        )
    con.commit()
    return source_id


def finish_source(container: Container, source_id: int, *, status: str, record_count: int) -> None:
    container.con.execute(
        "UPDATE sources SET ingest_status=?, record_count=?, imported_at=? WHERE id=?",
        (status, record_count, _now(), source_id),
    )
    container.con.commit()


def create_job(
    container: Container,
    *,
    path: str,
    source_id: int | None,
    args: dict[str, Any] | None = None,
) -> int:
    import json  # noqa: PLC0415

    con = container.con
    cur = con.execute(
        "INSERT INTO jobs(path, status, source_id, args_json, started_at, updated_at)"
        " VALUES (?, 'running', ?, ?, ?, ?)",
        (path, source_id, json.dumps(args or {}, default=str), _now(), _now()),
    )
    con.commit()
    return int(cur.lastrowid)


def update_job(
    container: Container,
    job_id: int,
    *,
    byte_offset: int | None = None,
    line_number: int | None = None,
    records_committed: int | None = None,
    duplicates: int | None = None,
    rejected: int | None = None,
    status: str | None = None,
    error_reason: str | None = None,
) -> None:
    sets: list[str] = ["updated_at=?"]
    values: list[Any] = [_now()]
    for column, value in (
        ("byte_offset", byte_offset),
        ("line_number", line_number),
        ("records_committed", records_committed),
        ("duplicates", duplicates),
        ("rejected", rejected),
        ("status", status),
        ("error_reason", error_reason),
    ):
        if value is not None:
            sets.append(f"{column}=?")
            values.append(value)
    values.append(job_id)
    container.con.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", values)
    container.con.commit()


def write_checkpoint(
    container: Container,
    *,
    job_id: int,
    offset: int,
    line_number: int,
    records_committed: int,
    digest: bytes | None,
    commit: bool = True,
) -> None:
    """The checkpoint is written INSIDE the data transaction, so a crash can never leave
    data committed past the last recorded offset (or an offset claiming data that is not
    there)."""
    container.con.execute(
        "INSERT INTO checkpoints(job_id, offset, line_number, records_committed, committed_at, digest)"
        " VALUES (?,?,?,?,?,?)",
        (job_id, offset, line_number, records_committed, _now(), digest),
    )
    if commit:
        container.con.commit()


def latest_checkpoint(container: Container, job_id: int) -> dict[str, Any] | None:
    row = container.con.execute(
        "SELECT offset, line_number, records_committed, committed_at, digest FROM checkpoints"
        " WHERE job_id=? ORDER BY offset DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    if not row:
        return None
    return {
        "offset": int(row[0]),
        "line_number": int(row[1]),
        "records_committed": int(row[2]),
        "committed_at": row[3],
        "digest": bytes(row[4]) if row[4] else None,
    }


def executable_sql_note() -> str:
    """Documentation hook: the writer never executes text from a corpus."""
    return "parameterized statements only"


__all__ = [
    "BatchWriter",
    "WriteStats",
    "create_job",
    "executable_sql_note",
    "finish_source",
    "latest_checkpoint",
    "update_job",
    "upsert_source",
    "write_checkpoint",
]
