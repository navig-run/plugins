"""Read-only data contracts for NAVIG OS surfaces.

The OS Security area should not import this package's internals, and this package should
not build a dashboard. These functions return plain JSON-serialisable dicts, redacted at
the source, so a UI can render corpus status, import progress, the breach library and
integrity warnings without touching SQLCipher directly.

Everything here is read-only and takes an already-open container: opening is the caller's
job because it needs the key.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import bloom, redact, schema

if TYPE_CHECKING:
    from .container import Container


def status(container: Container) -> dict[str, Any]:
    counts = container.counts()
    return {
        "path": str(container.path),
        "size_bytes": container.size_bytes,
        "encrypted": True,
        "cipher": container.cipher_version(),
        "kdf": container.kdf,
        "key_locked": container.key_locked,
        "schema_version": schema.schema_version(container.con),
        "records": counts["records"],
        "sources": counts["sources"],
        "occurrences": counts["occurrences"],
        "domains": counts["domains"],
        "pending_jobs": _pending_jobs(container),
        "last_import": _last_import(container),
        "bloom": bloom.stats(container),
        "redacted_by_default": True,
    }


def library(container: Container, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    rows = container.con.execute(
        "SELECT id, original_location, member_path, source_type, country_hint, language,"
        " vendor, date_leaked, provenance, classification_confidence, ingest_status,"
        " record_count, imported_at"
        " FROM sources ORDER BY id DESC LIMIT ? OFFSET ?",
        (max(1, min(limit, 1000)), max(0, offset)),
    ).fetchall()
    keys = ("id", "original_location", "member_path", "source_type", "country_hint",
            "language", "vendor", "date_leaked", "provenance", "confidence",
            "status", "records", "imported_at")
    return {
        "total": int(container.con.execute("SELECT COUNT(*) FROM sources").fetchone()[0]),
        "sources": [dict(zip(keys, row, strict=False)) for row in rows],
    }


def integrity(container: Container) -> dict[str, Any]:
    """A cheap subset of `verify` — the OS badge should not trigger a full page scan."""
    checks: list[dict[str, Any]] = []
    for name, sql in (
        ("orphan_records", "SELECT COUNT(*) FROM records r WHERE NOT EXISTS"
                           " (SELECT 1 FROM occurrences o WHERE o.record_id=r.id)"),
        ("orphan_occurrences", "SELECT COUNT(*) FROM occurrences o WHERE NOT EXISTS"
                               " (SELECT 1 FROM records r WHERE r.id=o.record_id)"),
        ("failed_sources", "SELECT COUNT(*) FROM sources WHERE ingest_status='failed'"),
    ):
        count = int(container.con.execute(sql).fetchone()[0])
        checks.append({"check": name, "ok": count == 0, "count": count})
    return {
        "ok": all(check["ok"] for check in checks),
        "checks": checks,
        "schema_version": schema.schema_version(container.con),
    }


def exposure_summary(container: Container) -> dict[str, Any]:
    """Counts only — no identities, no records. Safe to hand to an agent."""
    classes = container.con.execute(
        "SELECT key, COUNT(DISTINCT record_id) FROM attributes GROUP BY key ORDER BY 2 DESC LIMIT 20"
    ).fetchall()
    return {
        "records": int(container.con.execute("SELECT COUNT(*) FROM records").fetchone()[0]),
        "sources": int(container.con.execute("SELECT COUNT(*) FROM sources").fetchone()[0]),
        "top_attribute_keys": [{"key": key, "records": int(count)} for key, count in classes],
        "redaction": "identities are never included in this payload",
        "limits": redact.explain_limits(),
    }


def _pending_jobs(container: Container) -> int:
    return int(container.con.execute(
        "SELECT COUNT(*) FROM jobs WHERE status IN ('pending','running','paused')"
    ).fetchone()[0])


def _last_import(container: Container) -> dict[str, Any] | None:
    row = container.con.execute(
        "SELECT path, status, records_committed, updated_at FROM jobs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None
    return {"path": row[0], "status": row[1], "records": int(row[2] or 0), "updated_at": row[3]}
