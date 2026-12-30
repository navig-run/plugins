"""Search execution: exact identity, domain aggregation, metadata, exposure checks.

LATENCY SHAPE
-------------
Every identity lookup is `identity_key` (a 16-byte indexed BLOB) and is confirmed on
`identity_digest`, so the plan is a B-tree seek plus one row — no scan, no FTS, no LIKE.
`domain:` resolves through `records.domain_id` and the covering `(source_id, record_id)`
index. Only wildcard and bare-metadata terms scan, and those are the ones the compiled
SQL is shown for (`--explain`).

WHAT A RESULT IS ALLOWED TO CONTAIN
-----------------------------------
The projection never selects `password_digest`, `evidence`, `identity_digest` or any key
material. Redaction happens in `redact.py` on the way out, so a rendering bug cannot leak
a value that was never fetched.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from . import classify, crypto, normalize, query, redact
from .errors import QueryError

if TYPE_CHECKING:
    from .container import Container


@dataclass(slots=True)
class SearchResult:
    rows: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0
    elapsed_ms: float = 0.0
    sql: str = ""
    params: list[str] = field(default_factory=list)
    explain: list[str] = field(default_factory=list)
    query_text: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "query": self.query_text,
            "total": self.total,
            "returned": len(self.rows),
            "limit": self.limit,
            "offset": self.offset,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "rows": self.rows,
            "methods": self.explain,
        }


def search(
    container: Container,
    text: str,
    *,
    limit: int = 50,
    offset: int = 0,
    field_name: str | None = None,
    reveal: bool = False,
    audit: bool = True,
    actor: str | None = None,
) -> SearchResult:
    if limit < 1:
        raise QueryError("--limit must be at least 1")
    if offset < 0:
        raise QueryError("--offset cannot be negative")
    compiled = query.compile_query(
        container.search_key, text, field=field_name,
        token_resolver=_token_resolver(container),
    )
    started = time.perf_counter()

    total = int(container.con.execute(
        query.count_select(compiled.where_sql), compiled.params
    ).fetchone()[0])

    sql = query.compiled_select(compiled.where_sql, limit=limit, offset=offset)
    rows = container.con.execute(sql, compiled.params).fetchall()
    result = SearchResult(
        rows=_shape_rows(container, rows, reveal=reveal),
        total=total,
        limit=limit,
        offset=offset,
        elapsed_ms=(time.perf_counter() - started) * 1000,
        sql=sql.strip(),
        params=[str(p) for p in compiled.params],
        explain=compiled.explain,
        query_text=text,
    )
    container.audit("search", text, result_count=total, actor=actor, detail=field_name)
    return result


def _token_resolver(container: Container):
    """`source:` → a bounded id set, resolved once. Above 500 sources the subquery form
    is cheaper than a 500-element IN list, so it is left to the compiler."""
    def resolve(tokens: list[str]) -> list[int] | None:
        if not tokens:
            return None
        placeholders = ",".join("?" for _ in tokens)
        rows = container.con.execute(
            "SELECT source_id FROM source_tokens WHERE token IN"
            f" ({placeholders}) GROUP BY source_id"
            " HAVING COUNT(DISTINCT token) = ?",
            [*tokens, len(tokens)],
        ).fetchall()
        if not rows or len(rows) > 500:
            return None
        return [int(row[0]) for row in rows]

    return resolve


def _shape_rows(container: Container, rows: list[tuple[Any, ...]], *,
                reveal: bool) -> list[dict[str, Any]]:
    if not rows:
        return []
    ids = [int(r[0]) for r in rows]
    classes = _data_classes_for(container, ids)
    out: list[dict[str, Any]] = []
    for row in rows:
        record_id = int(row[0])
        item = {
            "id": record_id,
            "identity_kind": row[1],
            "normalized_value": row[2],
            "first_seen": row[3],
            "last_seen": row[4],
            "source_count": row[5],
            "password_len": row[6],
            "password_class": row[7],
            "record_classification": row[8],
            "domain": row[9],
            "occurrences": row[10],
            "source_types": (row[11] or "").split(",") if row[11] else [],
            "data_classes": classes.get(record_id, []),
        }
        out.append(redact.redact_row(item, reveal=reveal))
    return out


def _data_classes_for(container: Container, ids: list[int]) -> dict[int, list[str]]:
    """One query for the whole page, not one per row."""
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = container.con.execute(
        f"SELECT record_id, key FROM attributes WHERE record_id IN ({placeholders})", ids
    ).fetchall()
    mapped: dict[int, set[str]] = {}
    for record_id, key in rows:
        data_class = classify._ATTR_CLASS_MAP.get(key)  # noqa: SLF001 - one mapping, shared
        if data_class:
            mapped.setdefault(int(record_id), set()).add(data_class)
    for record_row in container.con.execute(
        f"SELECT id, identity_kind, password_class FROM records WHERE id IN ({placeholders})",
        ids,
    ).fetchall():
        bucket = mapped.setdefault(int(record_row[0]), set())
        if record_row[1] in {"email", "username"}:
            bucket.add(str(record_row[1]))
        if record_row[2]:
            bucket.add("password_hash" if record_row[2] != "plaintext" else "password")
    return {k: sorted(v) for k, v in mapped.items()}


# ── exposure checks ────────────────────────────────────────────────────────


@dataclass(slots=True)
class ExposureCheck:
    found: bool
    kind: str
    subject: str            # already redacted for display at render time
    record_count: int = 0
    source_count: int = 0
    occurrence_count: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    data_classes: list[str] = field(default_factory=list)
    source_types: list[str] = field(default_factory=list)
    confidence: str = "low"
    severity: str = "info"
    recommendations: list[str] = field(default_factory=list)
    limits: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "kind": self.kind,
            "subject": self.subject,
            "records": self.record_count,
            "sources": self.source_count,
            "occurrences": self.occurrence_count,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "data_classes": self.data_classes,
            "source_types": self.source_types,
            "confidence": self.confidence,
            "severity": self.severity,
            "recommendations": self.recommendations,
            "limits": self.limits,
        }


def check_identity(container: Container, value: str, *, kind: str | None = None,
                   audit: bool = True) -> ExposureCheck:
    split = normalize.split_identity(value)
    if split is None:
        raise QueryError(f"'{value}' is not an email, username or phone number")
    detected_kind, normalized = split
    if kind and kind != detected_kind:
        detected_kind = kind
    key, digest = crypto.identity_keys(container.search_key, detected_kind, normalized)

    row = container.con.execute(
        "SELECT id, source_count, first_seen, last_seen, password_class"
        " FROM records WHERE identity_key=? AND identity_digest=?",
        (key, digest),
    ).fetchone()
    if not row and detected_kind == "username":
        # The handle may have been recorded as a secondary attribute because the same row
        # also carried an email address (a CSV with both `email` and `login` columns).
        row = container.con.execute(
            "SELECT r.id, r.source_count, r.first_seen, r.last_seen, r.password_class"
            " FROM records r JOIN attributes a ON a.record_id = r.id"
            " WHERE a.key = 'field:username' AND a.value = ? LIMIT 1",
            (normalized,),
        ).fetchone()
    if not row:
        check = ExposureCheck(
            found=False, kind=detected_kind, subject=normalized,
            recommendations=["rotate any credential this address ever used on a site you still control",
                             "enable MFA where available; a negative local result is not a safe result"],
            limits=redact.explain_limits(),
        )
        container.audit("check", normalized, result_count=0)
        return check

    record_id = int(row[0])
    occurrence = container.con.execute(
        "SELECT COUNT(DISTINCT source_id), COUNT(*), MIN(observed_at), MAX(observed_at)"
        " FROM occurrences WHERE record_id=?",
        (record_id,),
    ).fetchone()
    source_types = [
        r[0] for r in container.con.execute(
            "SELECT DISTINCT s.source_type FROM occurrences o JOIN sources s ON s.id=o.source_id"
            " WHERE o.record_id=?", (record_id,)
        ).fetchall() if r[0]
    ]
    classes = _data_classes_for(container, [record_id]).get(record_id, [])
    source_count = int(occurrence[0] or 0)
    severity = classify.severity_for(1, classes, source_count)
    check = ExposureCheck(
        found=True,
        kind=detected_kind,
        subject=normalized,
        record_count=1,
        source_count=source_count,
        occurrence_count=int(occurrence[1] or 0),
        first_seen=occurrence[2] or row[2],
        last_seen=occurrence[3] or row[3],
        data_classes=classes,
        source_types=sorted(source_types),
        confidence="high" if source_count >= 1 else "medium",
        severity=severity,
        recommendations=_recommendations(classes, source_count),
        limits=redact.explain_limits(),
    )
    container.audit("check", normalized, result_count=1)
    return check


def check_password(container: Container, password: str, *, audit: bool = True) -> dict[str, Any]:
    """Defensive statistics for a locally supplied password. Never returns identities."""
    key, digest = crypto.password_keys(container.search_key, password)
    row = container.con.execute(
        "SELECT COUNT(*), MIN(first_seen), MAX(last_seen) FROM records"
        " WHERE password_key=? AND password_digest=?",
        (key, digest),
    ).fetchone()
    count = int(row[0] or 0)
    result = {
        "checked": True,
        "present": count > 0,
        "records_sharing_it": count,
        "first_seen": row[1],
        "last_seen": row[2],
        "advice": (
            "This exact password appears in the local corpus. Treat it as compromised: change it "
            "everywhere it is still used, and never reuse it."
            if count
            else "Not found in the LOCAL corpus. That is not a clean bill of health."
        ),
        "limits": redact.explain_limits(),
    }
    container.audit("check-password", "<password-not-recorded>", result_count=count)
    _ = digest
    return result


def check_hash(container: Container, hash_value: str) -> dict[str, Any]:
    key, digest = crypto.password_keys(container.search_key, hash_value.strip().lower())
    count = int(container.con.execute(
        "SELECT COUNT(*) FROM records WHERE password_key=? AND password_digest=?", (key, digest)
    ).fetchone()[0])
    return {"present": count > 0, "records_sharing_it": count, "limits": redact.explain_limits()}


def _recommendations(classes: list[str], source_count: int) -> list[str]:
    recs = [
        "rotate this credential everywhere it is reused, highest-value account first",
        "enable MFA on every account reachable from this identity",
    ]
    if "password" in classes:
        recs.append("the password itself is in the corpus: assume it is public and never reuse it")
    if "password_hash" in classes:
        recs.append("only a hash was seen — rotate it anyway; weak hashes are recovered offline")
    if source_count >= 3:
        recs.append(f"seen in {source_count} separate sources: check for credential-stuffing exposure")
    for sensitive in ("passport", "national_id", "iban", "medical"):
        if sensitive in classes:
            recs.append(f"{sensitive} data is present: treat as an identity-theft exposure, not a login issue")
    return recs


# ── domains ────────────────────────────────────────────────────────────────


def domain_overview(container: Container, domain: str, *, limit: int = 10) -> dict[str, Any]:
    parsed = normalize.normalize_domain(domain)
    if not parsed:
        raise QueryError(f"'{domain}' is not a domain")
    normalized_domain = parsed[0]
    row = container.con.execute(
        "SELECT id FROM domains WHERE domain=?", (normalized_domain,)
    ).fetchone()
    if not row:
        return {
            "domain": normalized_domain, "found": False, "records": 0, "sources": 0,
            "limits": redact.explain_limits(),
        }
    domain_id = int(row[0])
    stats = container.con.execute(
        "SELECT COUNT(*), COUNT(DISTINCT o.source_id), MIN(o.observed_at), MAX(o.observed_at)"
        " FROM records r LEFT JOIN occurrences o ON o.record_id = r.id"
        " WHERE r.domain_id = ?",
        (domain_id,),
    ).fetchone()
    classes = [
        r[0] for r in container.con.execute(
            "SELECT DISTINCT a.key FROM attributes a JOIN records r ON r.id = a.record_id"
            " WHERE r.domain_id = ? LIMIT 200", (domain_id,)
        ).fetchall()
    ]
    types = [
        (row[0], row[1]) for row in container.con.execute(
            "SELECT s.source_type, COUNT(DISTINCT o.record_id) AS n"
            " FROM occurrences o JOIN sources s ON s.id = o.source_id"
            " JOIN records r ON r.id = o.record_id"
            " WHERE r.domain_id = ? GROUP BY s.source_type ORDER BY n DESC LIMIT ?",
            (domain_id, limit),
        ).fetchall()
    ]
    return {
        "domain": normalized_domain,
        "found": True,
        "records": int(stats[0] or 0),
        "sources": int(stats[1] or 0),
        "first_seen": stats[2],
        "last_seen": stats[3],
        "attribute_keys": classes,
        "source_types": [{"type": t, "records": n} for t, n in types],
        "severity": classify.severity_for(int(stats[0] or 0), ["email", "password"], int(stats[1] or 0)),
        "limits": redact.explain_limits(),
    }


def safe_url_decode(value: str) -> str:
    """Corpus values sometimes arrive percent-encoded; decode once, never twice."""
    return unquote(value)
