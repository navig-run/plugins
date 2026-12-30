"""`add` and the `jobs` group: the ingestion front door."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any

import typer

from .. import ingest
from ..errors import LeaksError
from ._common import (
    DbOption,
    DryRunOption,
    JsonOption,
    PassphraseStdinOption,
    ProgressReporter,
    console,
    emit_json,
    fail,
    fail_usage,
    human_bytes,
    load_config,
    open_container,
)


def register(app: typer.Typer) -> None:
    app.command("add")(cmd_add)

    jobs_app = typer.Typer(help="📥  Import jobs: list, inspect, resume.", no_args_is_help=True)
    jobs_app.command("list")(cmd_jobs_list)
    jobs_app.command("show")(cmd_jobs_show)
    jobs_app.command("resume")(cmd_jobs_resume)
    app.add_typer(jobs_app, name="jobs")


def _options_from_flags(**flags: Any) -> ingest.IngestOptions:
    cfg = load_config()
    return ingest.IngestOptions(
        workers=max(1, int(flags.get("workers") or cfg.ingest.workers)),
        batch_size=max(100, int(cfg.ingest.batch_size)),
        checkpoint_every=max(100, int(cfg.ingest.checkpoint_every)),
        keep_evidence=not bool(flags.get("no_evidence")),
        resume=bool(flags.get("resume")),
        force=bool(flags.get("force")),
        limit_bytes=flags.get("limit_bytes"),
        max_depth=int(flags.get("limit_depth") or cfg.ingest.max_archive_depth),
        max_member_bytes=int(cfg.ingest.max_member_bytes),
        max_archive_entries=int(cfg.ingest.max_archive_entries),
        max_compression_ratio=int(cfg.ingest.max_compression_ratio),
        source_name=flags.get("source_name"),
        source_type=flags.get("type_"),
        country=flags.get("country"),
        language=flags.get("language"),
        vendor=flags.get("vendor"),
        date_leaked=flags.get("date"),
        tags=list(flags.get("tags") or []),
    )


def cmd_add(
    paths: Annotated[list[str], typer.Argument(help="Files, archives or directories to import.")],
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    source_name: Annotated[str | None, typer.Option("--source-name")] = None,
    type_: Annotated[str | None, typer.Option("--type", help="Force the leak type.")] = None,
    country: Annotated[str | None, typer.Option("--country", help="Source country hint, e.g. RU.")] = None,
    language: Annotated[str | None, typer.Option("--language")] = None,
    vendor: Annotated[str | None, typer.Option("--vendor")] = None,
    tags: Annotated[list[str] | None, typer.Option("--tags", help="Repeatable tag.")] = None,
    date: Annotated[str | None, typer.Option("--date", help="Leak date, YYYY[-MM[-DD]].")] = None,
    workers: Annotated[
        int | None,
        typer.Option("--workers", min=1, max=32,
                     help="Parse threads. Measured: 1 is fastest for local disks "
                          "(parsing is GIL-bound); raise it only on slow/network volumes."),
    ] = None,
    dry_run: DryRunOption = False,
    resume: Annotated[bool, typer.Option("--resume", help="Continue interrupted jobs.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Re-import even if already present.")] = False,
    limit_bytes: Annotated[int | None, typer.Option("--limit-bytes", help="Stop after N bytes.")] = None,
    limit_depth: Annotated[int | None, typer.Option("--limit-depth", help="Max archive nesting.")] = None,
    no_evidence: Annotated[bool, typer.Option("--no-evidence", help="Do not keep the raw line.")] = False,
    archive_password_stdin: Annotated[
        bool, typer.Option("--archive-password-stdin",
                           help="Read the archive password from stdin (for encrypted 7z/zip/rar).")
    ] = False,
    quiet: Annotated[bool, typer.Option("--quiet")] = False,
    as_json: JsonOption = False,
) -> None:
    """Import files, archives or whole directories into the encrypted corpus.

    The source tree is never modified. `--dry-run` reports formats, volume and refusals
    without writing anything.
    """
    targets = [Path(p) for p in paths]
    archive_password: str | None = os.environ.get("NAVIG_LEAKS_ARCHIVE_PASSWORD")
    if archive_password_stdin and not passphrase_stdin:
        import sys as _sys  # noqa: PLC0415

        line = _sys.stdin.readline() if _sys.stdin is not None else ""
        archive_password = line.rstrip("\r\n") or None
        if not archive_password:
            fail_usage("nothing on stdin for --archive-password-stdin")
    elif archive_password_stdin and passphrase_stdin:
        fail_usage(
            "cannot read both the container passphrase and the archive password from stdin; "
            "set NAVIG_LEAKS_ARCHIVE_PASSWORD or unlock the container first"
        )
    options = _options_from_flags(
        workers=workers, source_name=source_name, type_=type_, country=country,
        language=language, vendor=vendor, tags=tags, date=date, resume=resume,
        force=force, limit_bytes=limit_bytes, limit_depth=limit_depth,
        no_evidence=no_evidence,
    )
    options.archive_password = archive_password

    missing = [str(t) for t in targets if not t.exists()]
    if missing:
        fail_usage("no such path: " + ", ".join(missing))

    if dry_run:
        plan = ingest.dry_run(targets, options)
        if as_json:
            emit_json(plan)
            return
        console.plain("DRY RUN — nothing is written")
        console.plain(f"  files       {plan['files']:,}")
        console.plain(f"  bytes       {human_bytes(float(plan['bytes']))}")
        console.plain(f"  estimated   ~{human_bytes(float(plan['estimated_container_bytes']))} container growth")
        console.plain(f"  workers     {plan['workers']}")
        if plan["formats"]:
            console.table(["Format", "Files"],
                          [[k, f"{v:,}"] for k, v in sorted(plan["formats"].items(),
                                                             key=lambda kv: -kv[1])])
        if plan["encodings"]:
            console.table(["Encoding", "Files"],
                          [[k, f"{v:,}"] for k, v in sorted(plan["encodings"].items(),
                                                             key=lambda kv: -kv[1])])
        if plan["refused"]:
            console.table(["Refused", "Reason"],
                          [[item["path"], item["reason"]] for item in plan["refused"][:40]])
        for hint in plan["hints"][:20]:
            console.warning(hint)
        return

    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        reporter = ProgressReporter(quiet=quiet)
        with reporter:
            report = ingest.run_ingest(container, targets, options, progress=reporter)
    finally:
        container.close()

    payload = report.as_dict()
    if as_json:
        emit_json(payload)
        return

    console.table(
        ["Metric", "Value"],
        [
            ["sources seen", f"{report.sources:,}"],
            ["completed", f"{report.completed:,}"],
            ["skipped (already imported)", f"{report.skipped:,}"],
            ["failed", f"{report.failed:,}"],
            ["records accepted", f"{report.accepted:,}"],
            ["duplicates collapsed", f"{report.duplicates:,}"],
            ["rejected rows", f"{report.rejected:,}"],
            ["new identities", f"{report.new_records:,}"],
            ["bytes read", human_bytes(report.bytes_read)],
            ["elapsed", f"{report.elapsed:.1f}s"],
            ["throughput", f"{report.records_per_second:,.0f} rows/s"],
        ],
    )
    if report.failures:
        console.warning(f"{len(report.failures)} source(s) failed — see `navig leaks jobs list`")
    console.success("import finished")
    console.dim("→ next: navig leaks status  |  navig leaks check --email-stdin")


# ── jobs ───────────────────────────────────────────────────────────────────


def cmd_jobs_list(
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    status: Annotated[str | None, typer.Option("--status")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 50,
    as_json: JsonOption = False,
) -> None:
    """Every import job with its progress and failure reason."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        sql = ("SELECT id, status, path, records_committed, duplicates, rejected, byte_offset,"
               " updated_at, error_reason FROM jobs")
        params: list[Any] = []
        if status:
            sql += " WHERE status=?"
            params.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = container.con.execute(sql, params).fetchall()
    finally:
        container.close()
    payload = [
        {"id": r[0], "status": r[1], "path": r[2], "records": r[3], "duplicates": r[4],
         "rejected": r[5], "bytes": r[6], "updated_at": r[7], "error": r[8]}
        for r in rows
    ]
    if as_json:
        emit_json(payload)
        return
    if not payload:
        console.info("no jobs yet")
        return
    console.table(
        ["ID", "Status", "Records", "Dups", "Rejected", "Path"],
        [[row["id"], row["status"], f"{row['records']:,}", f"{row['duplicates']:,}",
          f"{row['rejected']:,}", str(row["path"])[:80]] for row in payload],
    )


def cmd_jobs_show(
    job_id: Annotated[int, typer.Argument(help="Job id.")],
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    as_json: JsonOption = False,
) -> None:
    """One job: its counters and its checkpoints."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        row = container.con.execute(
            "SELECT id, path, status, byte_offset, line_number, records_committed, duplicates,"
            " rejected, error_reason, started_at, updated_at, source_id, args_json"
            " FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        if not row:
            fail_usage(f"no job with id {job_id}")
        checkpoints = container.con.execute(
            "SELECT offset, line_number, records_committed, committed_at FROM checkpoints"
            " WHERE job_id=? ORDER BY offset DESC LIMIT 20", (job_id,)
        ).fetchall()
    finally:
        container.close()
    payload = {
        "id": row[0], "path": row[1], "status": row[2], "byte_offset": row[3],
        "line_number": row[4], "records": row[5], "duplicates": row[6], "rejected": row[7],
        "error": row[8], "started_at": row[9], "updated_at": row[10], "source_id": row[11],
        "args": row[12],
        "checkpoints": [
            {"offset": c[0], "line": c[1], "records": c[2], "at": c[3]} for c in checkpoints
        ],
    }
    if as_json:
        emit_json(payload)
        return
    console.plain(f"job {payload['id']}  {payload['status']}  {payload['path']}")
    console.plain(f"  offset      {payload['byte_offset']:,} bytes · line {payload['line_number']:,}")
    console.plain(f"  committed   {payload['records']:,} · duplicates {payload['duplicates']:,}"
                  f" · rejected {payload['rejected']:,}")
    if payload["error"]:
        console.warning(f"  error       {payload['error']}")
    if payload["checkpoints"]:
        console.table(
            ["Offset", "Line", "Records", "At"],
            [[c["offset"], c["line"], c["records"], c["at"]] for c in payload["checkpoints"]],
        )


def cmd_jobs_resume(
    job_id: Annotated[int, typer.Argument(help="Job id to resume.")],
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    as_json: JsonOption = False,
) -> None:
    """Resume an interrupted job from its last verified checkpoint."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        row = container.con.execute("SELECT path, status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            fail_usage(f"no job with id {job_id}")
        path_text, status = row
        if status == "completed":
            console.info(f"job {job_id} already completed; nothing to resume")
            return
        source_path = Path(str(path_text).split("!")[0])
        if not source_path.exists():
            fail_usage(f"the source is gone: {source_path}")
        options = ingest.IngestOptions(resume=True)
        reporter = ProgressReporter()
        with reporter:
            report = ingest.run_ingest(container, [source_path], options, progress=reporter)
    except LeaksError as exc:
        fail(str(exc), getattr(exc, "exit_code", 1))
    finally:
        container.close()
    payload = report.as_dict()
    if as_json:
        emit_json(payload)
        return
    console.success(
        f"resumed job {job_id}: {report.accepted:,} accepted · "
        f"{report.duplicates:,} duplicates collapsed · {report.rejected:,} rejected"
    )
    console.dim("→ no occurrence was duplicated: the UNIQUE key on occurrences makes replay idempotent")
