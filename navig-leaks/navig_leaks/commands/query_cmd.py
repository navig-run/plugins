"""Query surface: check · search · exposure · sources · stats · report."""

from __future__ import annotations

import json as jsonlib
import sys
from typing import Annotated, Any

import typer

from .. import classify, paths, redact, search
from .. import exposure as exposure_mod
from .. import report as report_mod
from ..errors import LeaksError, QueryError, UnsafePath
from ._common import (
    DbOption,
    JsonOption,
    PassphraseStdinOption,
    console,
    emit_json,
    fail,
    fail_usage,
    open_container,
)


def register(app: typer.Typer) -> None:
    app.command("check")(cmd_check)
    app.command("search")(cmd_search)
    app.command("exposure")(cmd_exposure)
    app.command("stats")(cmd_stats)
    app.command("report")(cmd_report)

    sources_app = typer.Typer(help="📚  The breach library: sources, tags, classification.",
                              no_args_is_help=True)
    sources_app.command("list")(cmd_sources_list)
    sources_app.command("show")(cmd_sources_show)
    sources_app.command("tag")(cmd_sources_tag)
    sources_app.command("classify")(cmd_sources_classify)
    app.add_typer(sources_app, name="sources")


def _stdin_value(prompt: str) -> str:
    line = sys.stdin.readline() if sys.stdin is not None else ""
    value = line.rstrip("\r\n")
    if not value:
        fail_usage(f"nothing on stdin for {prompt}")
    return value


# ── check ──────────────────────────────────────────────────────────────────


def cmd_check(
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    email: Annotated[str | None, typer.Option("--email", help="Address to check.")] = None,
    email_stdin: Annotated[bool, typer.Option("--email-stdin", help="Read the address from stdin.")] = False,
    username: Annotated[str | None, typer.Option("--username")] = None,
    domain: Annotated[str | None, typer.Option("--domain", help="Domain exposure instead.")] = None,
    password_stdin: Annotated[bool, typer.Option("--password-stdin",
                                                 help="Check a password; never echoed or stored.")] = False,
    hash_stdin: Annotated[bool, typer.Option("--hash-stdin", help="Check a password hash.")] = False,
    as_json: JsonOption = False,
) -> None:
    """Is this identity, domain or credential present — and how exposed is it?

    A negative result means "not in this local corpus". It never means "safe".
    """
    modes = sum(bool(x) for x in (email, email_stdin, username, domain, password_stdin, hash_stdin))
    if modes == 0:
        fail_usage("choose one: --email-stdin, --email, --username, --domain, --password-stdin, --hash-stdin")
    if modes > 1:
        fail_usage("choose exactly one subject")
    # One stdin, one purpose. Reading the passphrase AND the subject from the same pipe
    # silently feeds the subject in as the key — the container then fails to open and the
    # error blames the passphrase. Refuse the ambiguous case instead.
    if passphrase_stdin and (email_stdin or password_stdin or hash_stdin):
        fail_usage(
            "cannot read both the passphrase and the subject from stdin. "
            "Store the key once (`navig leaks unlock --store`), set NAVIG_LEAKS_PASSPHRASE, "
            "or pass the subject as --email/--username/--domain."
        )

    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        if password_stdin:
            payload = search.check_password(container, _stdin_value("--password-stdin"))
            if as_json:
                emit_json(payload)
            else:
                state = "PRESENT" if payload["present"] else "not found"
                console.plain(f"password: {state} · {payload['records_sharing_it']:,} records share it")
                console.plain(f"  {payload['advice']}")
                for limit in payload["limits"]:
                    console.dim(f"  · {limit}")
            return

        if hash_stdin:
            payload = search.check_hash(container, _stdin_value("--hash-stdin"))
            if as_json:
                emit_json(payload)
            else:
                console.plain(
                    f"hash: {'PRESENT' if payload['present'] else 'not found'} · "
                    f"{payload['records_sharing_it']:,} matching records"
                )
            return

        if domain:
            data = search.domain_overview(container, domain)
            if as_json:
                emit_json(data)
            else:
                if not data["found"]:
                    console.info(f"{data['domain']}: no records in this corpus")
                else:
                    console.plain(f"{data['domain']}: {data['records']:,} records · "
                                  f"{data['sources']:,} sources · severity {data['severity']}")
                    console.plain(f"  first seen {data.get('first_seen') or '—'} · "
                                  f"last seen {data.get('last_seen') or '—'}")
                    if data["attribute_keys"]:
                        console.plain(f"  attributes {', '.join(data['attribute_keys'][:10])}")
                for limit in data["limits"]:
                    console.dim(f"  · {limit}")
            return

        subject = email or username or _stdin_value("--email-stdin")
        check = search.check_identity(container, subject, kind="email" if (email or email_stdin) else "username")
        if as_json:
            emit_json(check.as_dict())
            return
        _render_check(check)
    except (QueryError, LeaksError) as exc:
        fail(str(exc), getattr(exc, "exit_code", 1))
    finally:
        container.close()


def _render_check(check: search.ExposureCheck) -> None:
    masked = redact.redact_identity(check.kind, check.subject)
    if not check.found:
        console.info(f"{masked}: not found in this local corpus")
        console.plain("  This is a local-corpus result, not a clean bill of health.")
        for step in check.recommendations[:2]:
            console.dim(f"  · {step}")
        return
    console.plain(f"{masked}  ({check.kind})")
    console.table(
        ["Field", "Value"],
        [
            ["sources", f"{check.source_count:,}"],
            ["observations", f"{check.occurrence_count:,}"],
            ["first seen", check.first_seen or "—"],
            ["last seen", check.last_seen or "—"],
            ["data classes", ", ".join(check.data_classes) or "—"],
            ["source types", ", ".join(check.source_types) or "—"],
            ["severity", check.severity.upper()],
        ],
    )
    console.plain("Recommended:")
    for index, step in enumerate(check.recommendations, 1):
        console.plain(f"  {index}. {step}")
    for limit in check.limits:
        console.dim(f"  · {limit}")


# ── search ─────────────────────────────────────────────────────────────────


def cmd_search(
    query: Annotated[str, typer.Argument(help="Query: email:…, domain:…, username:…, or a bare term.")],
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    field: Annotated[str | None, typer.Option("--field",
                                              help="email | username | domain | source | any")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 50,
    offset: Annotated[int, typer.Option("--offset")] = 0,
    reveal: Annotated[bool, typer.Option("--reveal", help="Show real identities (audited).")] = False,
    explain: Annotated[bool, typer.Option("--explain", help="Show the compiled SQL.")] = False,
    as_json: JsonOption = False,
    jsonl: Annotated[bool, typer.Option("--jsonl")] = False,
    csv: Annotated[bool, typer.Option("--csv")] = False,
    md: Annotated[bool, typer.Option("--md")] = False,
) -> None:
    """Structured search over the indexed corpus. Every term is a bound parameter."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        result = search.search(container, query, limit=limit, offset=offset, field_name=field,
                               reveal=reveal)
    except QueryError as exc:
        fail_usage(str(exc))
    finally:
        container.close()

    fmt = "json" if as_json else "jsonl" if jsonl else "csv" if csv else "md"
    if explain:
        console.dim("-- compiled SQL " + "-" * 40)
        console.dim(result.sql.replace("\n", " "))
        console.dim(f"-- params: {result.params}")
        console.dim(f"-- methods: {'; '.join(result.explain)}")
        console.dim("-" * 58)
    if fmt == "md" and not (md or as_json or jsonl or csv):
        # Terminal rendering: a compact table beats a markdown dump.
        if not result.rows:
            console.info(f"{result.total:,} matches" if result.total else "no matches")
            return
        console.table(
            ["Identity", "Kind", "Src", "Seen", "Data classes"],
            [[row["identity"], row["identity_kind"], row["source_count"],
              (row["last_seen"] or "—")[:10], ",".join(row["data_classes"])]
             for row in result.rows],
        )
        console.plain(f"{result.total:,} matching records · {len(result.rows)} shown · "
                      f"{result.elapsed_ms:.1f} ms")
        if not reveal:
            console.dim("identities masked; --reveal shows them and is audited")
        return
    typer.echo(report_mod.render_search(result, fmt))


# ── exposure ───────────────────────────────────────────────────────────────


def cmd_exposure(
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    domain: Annotated[str | None, typer.Option("--domain")] = None,
    country: Annotated[str | None, typer.Option("--country", help="ISO code, e.g. AU, ZA, EU.")] = None,
    scope: Annotated[str | None, typer.Option("--scope", help="'authorized' or 'corpus'.")] = None,
    as_json: JsonOption = False,
) -> None:
    """Aggregated defensive intelligence: counts, reuse, timeline, remediation order.

    `--country` scopes to one country tag; `--scope corpus` adds a per-country rollup.
    """
    chosen = [option for option in (domain, country, scope) if option]
    if len(chosen) > 1:
        fail_usage("choose one of --domain, --country, --scope")
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        overview = exposure_mod.overview(container, domain=domain, country=country, scope=scope)
        payload = overview.as_dict()
    except QueryError as exc:
        fail_usage(str(exc))
    finally:
        container.close()

    if as_json:
        emit_json(payload)
        return
    scope_info = payload["scope"]
    if payload.get("country_label") and scope_info["kind"] == "country":
        console.plain(f"country     {scope_info['value']} — {payload['country_label']}")
    else:
        console.plain(f"scope       {scope_info['kind']}: {scope_info['value']}")
    console.plain(f"severity    {payload['severity'].upper()}")
    console.table(
        ["Metric", "Value"],
        [
            ["records observed", f"{payload['records']:,}"],
            ["distinct identities", f"{payload['identities']:,}"],
            ["observations", f"{payload['occurrences']:,}"],
            ["sources", f"{payload['sources']:,}"],
            ["first seen", payload["first_seen"] or "—"],
            ["last seen", payload["last_seen"] or "—"],
        ],
    )
    if payload["data_classes"]:
        console.table(["Data class", "Records"],
                      [[entry["class"], f"{entry['records']:,}"] for entry in payload["data_classes"]])
    if payload.get("by_country"):
        console.table(
            ["Country", "Code", "Records", "Occurrences", "Sources"],
            [[entry["label"], entry["code"], f"{entry['records']:,}",
              f"{entry['occurrences']:,}", f"{entry['sources']:,}"]
             for entry in payload["by_country"]],
            title="Separation by country",
        )
    reuse = payload["password_reuse"]
    if reuse.get("shared_password_groups"):
        console.plain(f"password reuse  {reuse['shared_password_groups']:,} groups · "
                      f"{reuse['identities_involved']:,} identities · largest {reuse['largest_group']}")
    console.plain("Remediation:")
    for index, step in enumerate(payload["remediation"], 1):
        console.plain(f"  {index}. {step}")


# ── sources ────────────────────────────────────────────────────────────────


def cmd_sources_list(
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    type_: Annotated[str | None, typer.Option("--type")] = None,
    country: Annotated[str | None, typer.Option("--country")] = None,
    status: Annotated[str | None, typer.Option("--status")] = None,
    tag: Annotated[str | None, typer.Option("--tag")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 100,
    as_json: JsonOption = False,
) -> None:
    """The breach library, filtered."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        sql = ("SELECT s.id, s.source_type, s.country_hint, s.language, s.ingest_status,"
               " s.record_count, s.original_location, s.classification_confidence"
               " FROM sources s")
        where: list[str] = []
        params: list[Any] = []
        if type_:
            where.append("s.source_type = ?")
            params.append(type_)
        if country:
            where.append("s.country_hint = ?")
            params.append(country.upper())
        if status:
            where.append("s.ingest_status = ?")
            params.append(status)
        if tag:
            where.append("s.id IN (SELECT source_id FROM tags WHERE tag = ?)")
            params.append(tag)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY s.id DESC LIMIT ?"
        params.append(limit)
        rows = container.con.execute(sql, params).fetchall()
        total = int(container.con.execute("SELECT COUNT(*) FROM sources").fetchone()[0])
    finally:
        container.close()
    payload = [
        {"id": r[0], "type": r[1], "country": r[2], "language": r[3], "status": r[4],
         "records": r[5], "location": r[6], "confidence": r[7]}
        for r in rows
    ]
    if as_json:
        emit_json({"total": total, "sources": payload})
        return
    if not payload:
        console.info(f"no sources match (corpus holds {total:,})")
        return
    console.table(
        ["ID", "Type", "Ctry", "Status", "Records", "Conf", "Location"],
        [[row["id"], row["type"], row["country"] or "—", row["status"],
          f"{row['records']:,}", f"{row['confidence']:.2f}", str(row["location"])[-60:]]
         for row in payload],
    )
    console.plain(f"{len(payload)} shown of {total:,} sources")


def cmd_sources_show(
    source_id: Annotated[int, typer.Argument(help="Source id.")],
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    as_json: JsonOption = False,
) -> None:
    """One source: classification, confidence, evidence, tags, counts."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        row = container.con.execute(
            "SELECT id, original_location, member_path, size_raw, size_compressed, source_type,"
            " country_hint, language, vendor, date_leaked, provenance, classification_confidence,"
            " ingest_status, imported_at, notes, record_count, logical_archive_id"
            " FROM sources WHERE id=?", (source_id,)
        ).fetchone()
        if not row:
            fail_usage(f"no source with id {source_id}")
        tags = [r[0] for r in container.con.execute(
            "SELECT tag FROM tags WHERE source_id=? ORDER BY tag", (source_id,)).fetchall()]
        top = container.con.execute(
            "SELECT COUNT(*) FROM occurrences WHERE source_id=?", (source_id,)).fetchone()[0]
    finally:
        container.close()
    payload = {
        "id": row[0], "location": row[1], "member_path": row[2], "size_raw": row[3],
        "size_compressed": row[4], "type": row[5], "country": row[6], "language": row[7],
        "vendor": row[8], "date_leaked": row[9], "provenance": row[10],
        "confidence": row[11], "status": row[12], "imported_at": row[13], "notes": row[14],
        "records": row[15], "archive_id": row[16], "tags": tags, "occurrences": int(top),
    }
    if as_json:
        emit_json(payload)
        return
    console.plain(f"source {payload['id']}  {payload['type']}  {payload['status']}")
    console.plain(f"  location    {payload['location']}")
    if payload["member_path"]:
        console.plain(f"  member      {payload['member_path']}")
    console.plain(f"  size        {payload['size_raw']:,} bytes")
    console.plain(f"  classification confidence {payload['confidence']:.2f}")
    console.plain(f"  country/language {payload['country'] or '—'} / {payload['language'] or '—'}")
    console.plain(f"  vendor      {payload['vendor'] or '—'}   date {payload['date_leaked'] or '—'}")
    console.plain(f"  provenance  {payload['provenance'] or '—'}")
    console.plain(f"  records     {payload['records']:,} · occurrences {payload['occurrences']:,}")
    if payload["tags"]:
        console.plain(f"  tags        {', '.join(payload['tags'])}")
    if payload["notes"]:
        console.plain(f"  notes       {payload['notes']}")
    console.dim("  confidence is a sum of recorded evidence, not a verdict — see docs/CLASSIFICATION.md")


def cmd_sources_tag(
    source_id: Annotated[int, typer.Argument(help="Source id.")],
    tag: Annotated[str, typer.Argument(help="Tag to add (e.g. verified).")],
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    remove: Annotated[bool, typer.Option("--remove")] = False,
    as_json: JsonOption = False,
) -> None:
    """Add or remove a manual tag on a source. Manual tags win over auto-classification."""
    from datetime import datetime, timezone  # noqa: PLC0415

    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        exists = container.con.execute("SELECT 1 FROM sources WHERE id=?", (source_id,)).fetchone()
        if not exists:
            fail_usage(f"no source with id {source_id}")
        if remove:
            container.con.execute("DELETE FROM tags WHERE source_id=? AND tag=?", (source_id, tag))
        else:
            container.con.execute(
                "INSERT OR IGNORE INTO tags(source_id, tag, manual, created_at) VALUES (?,?,1,?)",
                (source_id, tag, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
        container.con.commit()
        tags = [r[0] for r in container.con.execute(
            "SELECT tag FROM tags WHERE source_id=? ORDER BY tag", (source_id,)).fetchall()]
    finally:
        container.close()
    if as_json:
        emit_json({"source_id": source_id, "tags": tags})
        return
    console.success(f"source {source_id} tags: {', '.join(tags) or '(none)'}")


def cmd_sources_classify(
    source_id: Annotated[int, typer.Argument(help="Source id.")],
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    as_json: JsonOption = False,
) -> None:
    """Show why a source was classified the way it was (recorded evidence)."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        row = container.con.execute(
            "SELECT original_location, source_type, classification_confidence, notes,"
            " country_hint, language, vendor, date_leaked FROM sources WHERE id=?", (source_id,)
        ).fetchone()
        if not row:
            fail_usage(f"no source with id {source_id}")
        rules = container.con.execute(
            "SELECT name, pattern, priority FROM classification_rules WHERE enabled=1"
            " ORDER BY priority DESC").fetchall()
    finally:
        container.close()
    try:
        evidence = jsonlib.loads(row[3]) if row[3] else []
    except (ValueError, TypeError):
        evidence = [str(row[3])]
    payload = {
        "source_id": source_id,
        "location": row[0],
        "leak_type": row[1],
        "confidence": row[2],
        "country": row[4],
        "language": row[5],
        "vendor": row[6],
        "date_leaked": row[7],
        "evidence": evidence,
        "rules": [{"name": r[0], "pattern": r[1], "priority": r[2]} for r in rules],
    }
    if as_json:
        emit_json(payload)
        return
    console.plain(f"source {source_id}: {payload['leak_type']} "
                  f"(confidence {payload['confidence']:.2f})")
    console.plain("evidence:")
    for item in evidence or ["(none recorded)"]:
        console.plain(f"  · {item}")
    console.dim(f"{len(payload['rules'])} classification rules are active; "
                "edit them in the container's classification_rules table")


# ── stats ──────────────────────────────────────────────────────────────────


def cmd_stats(db: DbOption = None, passphrase_stdin: PassphraseStdinOption = False,
              as_json: JsonOption = False) -> None:
    """Corpus statistics: what was imported, what it contains, how it is classified."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        counts = container.counts()
        by_type = container.con.execute(
            "SELECT source_type, COUNT(*), SUM(record_count) FROM sources"
            " GROUP BY source_type ORDER BY 3 DESC").fetchall()
        by_country = container.con.execute(
            "SELECT COALESCE(country_hint,'—'), COUNT(*), SUM(record_count) FROM sources"
            " GROUP BY 1 ORDER BY 3 DESC LIMIT 20").fetchall()
        status = container.con.execute(
            "SELECT ingest_status, COUNT(*) FROM sources GROUP BY 1").fetchall()
        attr_keys = container.con.execute(
            "SELECT key, COUNT(*) FROM attributes GROUP BY key ORDER BY 2 DESC LIMIT 20").fetchall()
        reuse = container.con.execute(
            "SELECT COUNT(*) FROM (SELECT password_digest FROM records"
            " WHERE password_digest IS NOT NULL GROUP BY password_digest HAVING COUNT(*) > 1)"
        ).fetchone()[0]
        payload = {
            **counts,
            "size_bytes": container.size_bytes,
            "by_type": [{"type": t, "sources": s, "records": int(r or 0)} for t, s, r in by_type],
            "by_country": [
                {"country": c, "label": classify.country_label(None if c == "—" else c),
                 "sources": n, "records": int(r or 0)}
                for c, n, r in by_country
            ],
            "by_status": [{"status": s, "sources": n} for s, n in status],
            "attribute_keys": [{"key": k, "rows": n} for k, n in attr_keys],
            "shared_password_groups": int(reuse or 0),
        }
    finally:
        container.close()
    if as_json:
        emit_json(payload)
        return
    console.table(
        ["Metric", "Value"],
        [["sources", f"{payload['sources']:,}"], ["records", f"{payload['records']:,}"],
         ["occurrences", f"{payload['occurrences']:,}"], ["domains", f"{payload['domains']:,}"],
         ["attributes", f"{payload['attributes']:,}"],
         ["shared password groups", f"{payload['shared_password_groups']:,}"]],
    )
    if payload["by_type"]:
        console.table(["Leak type", "Sources", "Records"],
                      [[e["type"], e["sources"], f"{e['records']:,}"] for e in payload["by_type"]])
    if payload["by_country"]:
        console.table(["Country", "Code", "Sources", "Records"],
                      [[e["label"], e["country"], e["sources"], f"{e['records']:,}"]
                       for e in payload["by_country"]],
                      title="Separation by country")
    if payload["by_status"]:
        console.table(["Status", "Sources"],
                      [[e["status"], e["sources"]] for e in payload["by_status"]])


# ── report ─────────────────────────────────────────────────────────────────


def cmd_report(
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    domain: Annotated[str | None, typer.Option("--domain")] = None,
    country: Annotated[str | None, typer.Option("--country", help="ISO code, e.g. AU, ZA, EU.")] = None,
    scope: Annotated[str | None, typer.Option("--scope")] = None,
    summary: Annotated[bool, typer.Option("--summary", help="Corpus-wide summary.")] = False,
    fmt: Annotated[str, typer.Option("--format", help="md | json | csv")] = "md",
    out: Annotated[str | None, typer.Option("--out", help="Write to a file.")] = None,
    redacted: Annotated[bool, typer.Option("--redacted/--no-redacted")] = True,
    force: Annotated[bool, typer.Option("--force", help="Replace an existing --out file.")] = False,
) -> None:
    """Write a redacted report for a client, an incident, or the record.

    Reports are always redacted. `--no-redacted` is not accepted: revealing identities is
    a separate, audited action (`search --reveal`).
    """
    if fmt not in {"md", "json", "csv"}:
        fail_usage("--format accepts md, json or csv")
    if not redacted:
        fail_usage(
            "reports are redacted by design. To see real identities, run "
            "`navig leaks search … --reveal` (audited) and report from that."
        )

    target = paths.resolve_typed_path(out) if out else None
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        refusal = paths.overwrite_reason(target, container.path, force=force) if target else None
        if refusal:
            raise UnsafePath(refusal)
        if country:
            data = exposure_mod.overview(container, country=country).as_dict()
        elif summary or not domain:
            data = exposure_mod.overview(container, scope=scope or "corpus").as_dict()
        else:
            data = exposure_mod.overview(container, domain=domain).as_dict()
        content = report_mod.render_overview(data, fmt)
        container.audit("report", (country or domain or scope or "corpus"),
                        result_count=data.get("records", 0))
    except (QueryError, LeaksError) as exc:
        fail(str(exc), getattr(exc, "exit_code", 1))
    finally:
        container.close()

    if target:
        report_mod.write_report(target, content)
        console.success(f"report written: {target}")
        console.dim("  identities are masked; the file contains no password material")
    else:
        typer.echo(content)
