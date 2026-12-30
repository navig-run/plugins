"""Exposure intelligence: aggregates that answer "how bad is this, and what first".

EVERY NUMBER IS A COUNT OF OBSERVATIONS, NOT OF PEOPLE
------------------------------------------------------
The corpus contains identities, not verified humans. Two addresses may belong to one
person and one address may belong to a shared mailbox. This module therefore never emits
"23 people affected" — it emits "23 distinct email addresses were observed", which is
what the data can actually support. That distinction is the difference between an
incident report and fiction (spec §8.3: no unverified person-level identity linking).

PASSWORD REUSE IS MEASURED WITHOUT PASSWORDS
--------------------------------------------
Reuse is counted by grouping on the keyed password digest: a group of N records sharing
one digest is N identities that used the same password. The password itself is never
selected, never counted in plaintext, and cannot be recovered from the digest without
the container key.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import classify, normalize, redact
from .errors import QueryError

if TYPE_CHECKING:
    from .container import Container


# Keys the parsers write for bookkeeping. They are searchable but they are not data
# classes, and counting them as such inflates every report.
_INTERNAL_ATTRS = frozenset({"sql_statement", "log_format", "unparsed_identity", "domain"})


@dataclass(slots=True)
class ExposureOverview:
    scope_kind: str
    scope_value: str
    country_label: str | None = None
    records: int = 0
    identities: int = 0
    occurrences: int = 0
    sources: int = 0
    domains: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    data_classes: list[dict[str, Any]] = field(default_factory=list)
    timeline: list[dict[str, Any]] = field(default_factory=list)
    source_types: list[dict[str, Any]] = field(default_factory=list)
    by_country: list[dict[str, Any]] = field(default_factory=list)
    repeat_exposure: list[dict[str, Any]] = field(default_factory=list)
    password_reuse: dict[str, Any] = field(default_factory=dict)
    severity: str = "info"
    remediation: list[str] = field(default_factory=list)
    limits: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "scope": {"kind": self.scope_kind, "value": self.scope_value},
            "country_label": self.country_label,
            "by_country": self.by_country,
            "records": self.records,
            "identities": self.identities,
            "occurrences": self.occurrences,
            "sources": self.sources,
            "domains": self.domains,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "data_classes": self.data_classes,
            "timeline": self.timeline,
            "source_types": self.source_types,
            "repeat_exposure": self.repeat_exposure,
            "password_reuse": self.password_reuse,
            "severity": self.severity,
            "remediation": self.remediation,
            "limits": self.limits,
        }


def overview(container: Container, *, domain: str | None = None,
             country: str | None = None, scope: str | None = None) -> ExposureOverview:
    if country:
        return _country_overview(container, country)
    if domain:
        parsed = normalize.normalize_domain(domain)
        if not parsed:
            raise QueryError(f"'{domain}' is not a domain")
        return _domain_overview(container, parsed[0])
    if scope and scope != "authorized" and scope != "corpus":
        raise QueryError("--scope accepts 'authorized' or 'corpus'")
    return _corpus_overview(container)


def _base_filter(domain_ids: list[int] | None) -> tuple[str, list[Any]]:
    """Scope filter. A domain scope includes its subdomains: a leak of shop.example.com
    is a leak of example.com's perimeter, and a report that omits it understates the
    exposure it was asked about."""
    if not domain_ids:
        return "1=1", []
    placeholders = ",".join("?" for _ in domain_ids)
    return f"r.domain_id IN ({placeholders})", list(domain_ids)


def _domain_overview(container: Container, domain: str) -> ExposureOverview:
    # No LIKE here: a domain is matched exactly or as a dotted suffix, so the wildcard
    # characters in LIKE can never widen the scope and no ESCAPE clause is needed.
    rows = container.con.execute(
        "SELECT id FROM domains"
        " WHERE domain = ?1"
        "    OR (length(domain) > length(?1)"
        "        AND substr(domain, -length(?1) - 1) = '.' || ?1)",
        (domain,),
    ).fetchall()
    out = ExposureOverview("domain", domain, limits=redact.explain_limits())
    if not rows:
        out.remediation = [
            "no records for this domain in the local corpus",
            "confirm the corpus actually covers this vendor before drawing a conclusion",
        ]
        return out
    domain_ids = [int(r[0]) for r in rows]
    where, params = _base_filter(domain_ids)

    stats = container.con.execute(
        f"SELECT COUNT(*), COUNT(DISTINCT r.identity_kind || ':' || r.identity_digest),"
        f" MIN(r.first_seen), MAX(r.last_seen) FROM records r WHERE {where}", params
    ).fetchone()
    out.records = int(stats[0] or 0)
    out.identities = int(stats[1] or 0)
    out.first_seen = stats[2]
    out.last_seen = stats[3]

    out.occurrences = int(container.con.execute(
        f"SELECT COUNT(*) FROM occurrences o JOIN records r ON r.id=o.record_id WHERE {where}",
        params,
    ).fetchone()[0] or 0)
    out.sources = int(container.con.execute(
        f"SELECT COUNT(DISTINCT o.source_id) FROM occurrences o JOIN records r ON r.id=o.record_id"
        f" WHERE {where}", params,
    ).fetchone()[0] or 0)

    out.data_classes = _data_class_counts(container, where, params)
    out.timeline = _timeline(container, where, params)
    out.source_types = _source_type_counts(container, where, params)
    out.password_reuse = _password_reuse(container, where, params)
    out.repeat_exposure = _repeat_exposure(container, where, params)
    classes = [entry["class"] for entry in out.data_classes]
    out.severity = classify.severity_for(out.records, classes, out.sources)
    out.remediation = _remediation(out)
    return out


def _country_overview(container: Container, country: str) -> ExposureOverview:
    """One country, or one region code (EU/AS/AF/LA), as a scope of its own."""
    code = country.strip().upper()
    if not (len(code) == 2 and code.isalpha()):
        raise QueryError("--country takes an ISO-3166-1 alpha-2 code, e.g. AU, ZA, EU")
    label = classify.country_label(code)
    out = ExposureOverview("country", code, country_label=label, limits=redact.explain_limits())
    where = ("r.id IN (SELECT o2.record_id FROM occurrences o2"
             " JOIN sources s2 ON s2.id = o2.source_id WHERE s2.country_hint = ?)")
    params: list[Any] = [code]

    sources = container.con.execute(
        "SELECT COUNT(*) FROM sources WHERE country_hint = ?", (code,)
    ).fetchone()[0]
    if not sources:
        out.remediation = [
            f"no source in the local corpus is tagged {code} ({label})",
            "check `navig leaks stats` for the countries that ARE present",
        ]
        return out
    out.sources = int(sources)

    stats = container.con.execute(
        f"SELECT COUNT(*), COUNT(DISTINCT r.identity_kind || ':' || r.identity_digest),"
        f" MIN(r.first_seen), MAX(r.last_seen) FROM records r WHERE {where}", params
    ).fetchone()
    out.records = int(stats[0] or 0)
    out.identities = int(stats[1] or 0)
    out.first_seen = stats[2]
    out.last_seen = stats[3]
    out.occurrences = int(container.con.execute(
        f"SELECT COUNT(*) FROM occurrences o WHERE o.record_id IN"
        f" (SELECT r.id FROM records r WHERE {where})", params
    ).fetchone()[0] or 0)
    out.data_classes = _data_class_counts(container, where, params)
    out.timeline = _timeline(container, where, params)
    out.source_types = _source_type_counts(container, where, params)
    out.password_reuse = _password_reuse(container, where, params)
    out.repeat_exposure = _repeat_exposure(container, where, params)
    classes = [entry["class"] for entry in out.data_classes]
    out.severity = classify.severity_for(out.records, classes, out.sources)
    out.remediation = _remediation(out)
    return out


def country_rollup(container: Container) -> list[dict[str, Any]]:
    """Record counts per country tag — the separation view."""
    rows = container.con.execute(
        "SELECT s.country_hint, COUNT(DISTINCT o.record_id), COUNT(*), COUNT(DISTINCT s.id)"
        " FROM occurrences o JOIN sources s ON s.id = o.source_id"
        " GROUP BY s.country_hint ORDER BY 2 DESC"
    ).fetchall()
    return [
        {"code": row[0] or "—", "label": classify.country_label(row[0]),
         "records": int(row[1]), "occurrences": int(row[2]), "sources": int(row[3])}
        for row in rows
    ]


def _corpus_overview(container: Container) -> ExposureOverview:
    counts = container.counts()
    out = ExposureOverview("corpus", "authorized corpus", limits=redact.explain_limits())
    out.records = counts["records"]
    out.identities = counts["records"]
    out.occurrences = counts["occurrences"]
    out.sources = counts["sources"]
    out.domains = counts["domains"]
    stats = container.con.execute(
        "SELECT MIN(first_seen), MAX(last_seen) FROM records"
    ).fetchone()
    out.first_seen, out.last_seen = stats[0], stats[1]
    out.data_classes = _data_class_counts(container, "1=1", [])
    out.timeline = _timeline(container, "1=1", [])
    out.source_types = _source_type_counts(container, "1=1", [])
    out.by_country = country_rollup(container)
    out.password_reuse = _password_reuse(container, "1=1", [])
    out.repeat_exposure = _repeat_exposure(container, "1=1", [])
    classes = [entry["class"] for entry in out.data_classes]
    out.severity = classify.severity_for(out.records, classes, out.sources)
    out.remediation = _remediation(out)
    return out


def _data_class_counts(container: Container, where: str, params: list[Any]) -> list[dict[str, Any]]:
    rows = container.con.execute(
        f"SELECT a.key, COUNT(DISTINCT a.record_id) AS n FROM attributes a"
        f" JOIN records r ON r.id = a.record_id WHERE {where}"
        f" GROUP BY a.key ORDER BY n DESC LIMIT 40",
        params,
    ).fetchall()
    merged: dict[str, int] = {}
    for key, count in rows:
        if key.startswith("field:") or key in _INTERNAL_ATTRS:
            continue          # parser bookkeeping, not a data class
        data_class = classify._ATTR_CLASS_MAP.get(key, key)  # noqa: SLF001
        merged[data_class] = merged.get(data_class, 0) + int(count)
    column_counts = container.con.execute(
        f"SELECT SUM(CASE WHEN r.identity_kind='email' THEN 1 ELSE 0 END),"
        f" SUM(CASE WHEN r.password_digest IS NOT NULL THEN 1 ELSE 0 END),"
        f" SUM(CASE WHEN r.password_class IS NOT NULL AND r.password_class != 'plaintext' THEN 1 ELSE 0 END)"
        f" FROM records r WHERE {where}",
        params,
    ).fetchone()
    for label, value in (("email", column_counts[0]), ("password", column_counts[1]),
                         ("password_hash", column_counts[2])):
        if value:
            merged[label] = merged.get(label, 0) + int(value)
    return [{"class": k, "records": v} for k, v in sorted(merged.items(), key=lambda kv: -kv[1])]


def _timeline(container: Container, where: str, params: list[Any]) -> list[dict[str, Any]]:
    rows = container.con.execute(
        f"SELECT substr(COALESCE(r.last_seen, r.first_seen), 1, 7) AS period, COUNT(*) AS n"
        f" FROM records r WHERE {where} AND COALESCE(r.last_seen, r.first_seen) IS NOT NULL"
        f" GROUP BY period ORDER BY period LIMIT 120",
        params,
    ).fetchall()
    return [{"period": row[0], "records": int(row[1])} for row in rows if row[0]]


def _source_type_counts(container: Container, where: str, params: list[Any]) -> list[dict[str, Any]]:
    rows = container.con.execute(
        f"SELECT s.source_type, COUNT(DISTINCT o.record_id) AS n"
        f" FROM occurrences o JOIN sources s ON s.id = o.source_id"
        f" JOIN records r ON r.id = o.record_id WHERE {where}"
        f" GROUP BY s.source_type ORDER BY n DESC LIMIT 20",
        params,
    ).fetchall()
    return [{"type": row[0], "records": int(row[1])} for row in rows]


def _password_reuse(container: Container, where: str, params: list[Any]) -> dict[str, Any]:
    # Group on password_key (indexed), not password_digest: the same grouping with an
    # index the planner can use.
    row = container.con.execute(
        f"SELECT COUNT(*), COALESCE(SUM(n), 0), COALESCE(MAX(n), 0) FROM ("
        f"  SELECT r.password_key, COUNT(*) AS n FROM records r"
        f"  WHERE {where} AND r.password_key IS NOT NULL"
        f"  GROUP BY r.password_key HAVING COUNT(*) > 1)",
        params,
    ).fetchone()
    shared_passwords = int(row[0] or 0)
    identities_involved = int(row[1] or 0)
    largest_group = int(row[2] or 0)
    return {
        "shared_password_groups": shared_passwords,
        "identities_involved": identities_involved,
        "largest_group": largest_group,
        "note": ("counted on keyed digests; no password value is read or shown"
                 if shared_passwords else "no two records in scope share a password"),
    }


def _repeat_exposure(container: Container, where: str, params: list[Any]) -> list[dict[str, Any]]:
    rows = container.con.execute(
        f"SELECT r.identity_kind, r.source_count, COUNT(*) AS n FROM records r"
        f" WHERE {where} AND r.source_count > 1 GROUP BY r.identity_kind, r.source_count"
        f" ORDER BY r.source_count DESC LIMIT 20",
        params,
    ).fetchall()
    return [{"kind": row[0], "sources": int(row[1]), "records": int(row[2])} for row in rows]


def _remediation(out: ExposureOverview) -> list[str]:
    steps: list[str] = []
    classes = {entry["class"] for entry in out.data_classes}
    if "password" in classes:
        steps.append("force a password reset for every affected account, highest privilege first")
    if out.password_reuse.get("shared_password_groups"):
        steps.append(
            f"{out.password_reuse['shared_password_groups']} password groups are shared across "
            "identities — prioritise those resets and check for stuffing attempts"
        )
    if {"passport", "national_id"} & classes:
        steps.append("identity documents are involved: escalate to the identity-theft runbook, "
                     "not the password-reset one")
    if "iban" in classes or "card_bin" in classes:
        steps.append("payment data is involved: notify the fraud desk and review chargeback exposure")
    if out.sources >= 3:
        steps.append("exposure spans several leak sources: enable credential-stuffing detection on "
                     "the login path, not just a one-off reset")
    if not steps:
        steps.append("no high-value data class detected in scope; keep monitoring for new sources")
    steps.append("re-run this check after each import: severity changes as the corpus grows")
    return steps


def findings_upsert(container: Container, *, scope_kind: str, scope_value: str,
                    severity: str, title: str, evidence: dict[str, Any]) -> int:
    """Persist a finding. Evidence is a summary, never records."""
    import json  # noqa: PLC0415
    from datetime import datetime, timezone  # noqa: PLC0415

    cur = container.con.execute(
        "INSERT INTO findings(scope_kind, scope_value, severity, title, evidence_json, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (scope_kind, scope_value, severity, title,
         json.dumps(evidence, default=str)[:100_000],
         datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    container.con.commit()
    return int(cur.lastrowid)
