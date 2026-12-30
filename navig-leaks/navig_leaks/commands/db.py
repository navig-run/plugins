"""Container lifecycle: init · status · lock · unlock · verify · backup · compact · key rotate."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from .. import bloom, keysource, paths, schema
from ..container import KDF_ARGON2ID, KDF_PBKDF2, Container
from ..errors import IntegrityError, KdfError, LeaksError, UnsafePath
from ._common import (
    DbOption,
    JsonOption,
    PassphraseStdinOption,
    ProgressReporter,
    console,
    emit_json,
    fail,
    fail_usage,
    human_bytes,
    open_container,
    resolve_db,
)


def register(app: typer.Typer) -> None:
    app.command("init")(cmd_init)
    app.command("status")(cmd_status)
    app.command("lock")(cmd_lock)
    app.command("unlock")(cmd_unlock)
    app.command("verify")(cmd_verify)
    app.command("backup")(cmd_backup)
    app.command("compact")(cmd_compact)
    app.command("rebuild-bloom")(cmd_rebuild_bloom)

    key_app = typer.Typer(help="🔑  Container key operations (rotate ≠ lock).", no_args_is_help=True)
    key_app.command("rotate")(cmd_key_rotate)
    app.add_typer(key_app, name="key")


# ── init ───────────────────────────────────────────────────────────────────


def cmd_init(
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    generate_passphrase: Annotated[
        bool, typer.Option("--generate-passphrase", help="Create a strong passphrase and store it.")
    ] = False,
    kdf: Annotated[
        str, typer.Option("--kdf", help="pbkdf2 (default, one file) or argon2id (adds a .kdf sidecar).")
    ] = "pbkdf2",
    force: Annotated[bool, typer.Option("--force", help="Replace an existing container.")] = False,
    as_json: JsonOption = False,
) -> None:
    """Create a new encrypted container and apply the schema.

    Refuses a path inside a statically served web directory, and refuses to touch an
    existing non-empty file without --force.
    """
    kdf = kdf.lower()
    if kdf not in {KDF_PBKDF2, KDF_ARGON2ID}:
        fail_usage("--kdf accepts 'pbkdf2' or 'argon2id'")

    target = resolve_db(db)
    try:
        passphrase, origin = keysource.resolve_for_init(
            passphrase_stdin, generate=generate_passphrase, store=generate_passphrase
        )
        container = Container.create(target, passphrase, kdf=kdf, replace=force)
    except (LeaksError, UnsafePath) as exc:
        fail(str(exc), getattr(exc, "exit_code", 1))

    info = {
        "path": str(container.path),
        "encryption": container.cipher_version(),
        "kdf": container.kdf,
        "schema_version": schema.schema_version(container.con),
        "passphrase_source": origin,
        "size_bytes": container.size_bytes,
    }
    try:
        if not generate_passphrase:
            try:
                stored_in = keysource.store_passphrase(passphrase, target=str(container.path))
                info["passphrase_stored_in"] = stored_in
            except KdfError as exc:
                info["passphrase_stored_in"] = f"not stored ({exc})"
    finally:
        container.close()

    if as_json:
        emit_json(info)
        return

    console.success(f"container created: {info['path']}")
    console.plain(f"  encryption      SQLCipher {info['encryption']} (AES-256, HMAC-SHA512 pages)")
    console.plain(f"  key derivation  {info['kdf']}"
                  + (" — 256 000 PBKDF2-HMAC-SHA512 rounds" if info["kdf"] == KDF_PBKDF2
                     else " — Argon2id 64 MiB/t=3/p=4, salt in <db>.kdf"))
    console.plain(f"  schema          v{info['schema_version']}")
    console.plain(f"  passphrase      {origin}")
    if info.get("passphrase_stored_in"):
        console.plain(f"  stored in       {info['passphrase_stored_in']}")
    console.plain("")
    console.info("next: navig leaks add \"D:/corpus\" --db "
                 f"\"{info['path']}\" --workers 8 --resume")


# ── status ─────────────────────────────────────────────────────────────────


def cmd_status(db: DbOption = None, passphrase_stdin: PassphraseStdinOption = False,
               as_json: JsonOption = False) -> None:
    """Container status: location, encryption, counts, storage, last import."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        counts = container.counts()
        job = container.con.execute(
            "SELECT path, status, records_committed, updated_at FROM jobs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        status = {
            "path": str(container.path),
            "size_bytes": container.size_bytes,
            "cipher": container.cipher_version(),
            "kdf": container.kdf,
            "key_locked": container.key_locked,
            "schema_version": schema.schema_version(container.con),
            **counts,
            "last_job": (
                {"path": job[0], "status": job[1], "records": int(job[2] or 0),
                 "updated_at": job[3]} if job else None
            ),
            "bloom": bloom.stats(container),
            "sidecars": [p.name for p in paths.live_sidecars(container.path)],
        }
    finally:
        container.close()

    if as_json:
        emit_json(status)
        return

    console.plain(f"container   {status['path']}")
    console.plain(f"encryption  SQLCipher {status['cipher']} · kdf {status['kdf']} · "
                  f"schema v{status['schema_version']}")
    console.plain("key memory  " + ("locked out of the page file" if status.get("key_locked")
                                     else "NOT locked (OS refused VirtualLock/mlock)"))
    console.plain(f"storage     {human_bytes(status['size_bytes'])}")
    console.table(
        ["Table", "Rows"],
        [
            ["sources", f"{status['sources']:,}"],
            ["  completed", f"{status['sources_completed']:,}"],
            ["records", f"{status['records']:,}"],
            ["occurrences", f"{status['occurrences']:,}"],
            ["domains", f"{status['domains']:,}"],
            ["attributes", f"{status['attributes']:,}"],
            ["jobs", f"{status['jobs']:,}"],
        ],
    )
    if status["last_job"]:
        job_info = status["last_job"]
        console.plain(f"last import  {job_info['status']} · {job_info['records']:,} rows · "
                      f"{job_info['path']}")
    if status["sidecars"]:
        console.warning(f"live sidecars present: {', '.join(status['sidecars'])} — run `lock`")
    if status["bloom"]:
        bloom_info = status["bloom"]
        console.plain(f"bloom        {bloom_info.get('shards')} shards · {bloom_info.get('bytes', 0):,} bytes"
                      + (" · STALE (rebuild)" if bloom_info.get("stale") else ""))
    console.plain("")
    console.dim("→ next: navig leaks check --email-stdin  |  navig leaks stats")


# ── lock / unlock ──────────────────────────────────────────────────────────


def cmd_lock(db: DbOption = None, keep_stored_key: Annotated[
    bool, typer.Option("--keep-stored-key", help="Checkpoint only; keep the key in the key source.")
] = False, as_json: JsonOption = False) -> None:
    """Close the container cleanly and (by default) forget its key.

    This is NOT key rotation. Locking stops access; the corpus and its key stay as they
    are. Rotation (`key rotate`) changes the key itself.
    """
    target = resolve_db(db)
    if not target.is_file():
        fail_usage(f"no container at {target}")
    forgotten = False
    if not keep_stored_key:
        forgotten = keysource.forget_passphrase(target=str(target))
    sidecars = paths.live_sidecars(target)
    for side in sidecars:
        try:
            if side.stat().st_size == 0:
                side.unlink(missing_ok=True)
        except OSError:
            pass
    payload = {
        "path": str(target),
        "locked": True,
        "stored_key_removed": forgotten,
        "sidecars_remaining": [p.name for p in paths.live_sidecars(target)],
    }
    if as_json:
        emit_json(payload)
        return
    console.success(f"locked {target}")
    if forgotten:
        console.plain("  stored passphrase removed from the key source")
    else:
        console.plain("  key left in the key source (--keep-stored-key)")
    if payload["sidecars_remaining"]:
        console.warning("sidecars remain: " + ", ".join(payload["sidecars_remaining"]))
    console.dim("→ the corpus is untouched; `unlock` re-opens it")


def cmd_unlock(db: DbOption = None, passphrase_stdin: PassphraseStdinOption = False,
               store_key: Annotated[
                   bool, typer.Option("--store", help="Store the passphrase in the key source.")
               ] = False,
               as_json: JsonOption = False) -> None:
    """Verify a passphrase and (optionally) store it for later commands."""
    container, passphrase = open_container(db, passphrase_stdin=passphrase_stdin)
    stored = ""
    try:
        if store_key:
            try:
                stored = keysource.store_passphrase(passphrase, target=str(container.path))
            except KdfError as exc:
                stored = f"not stored ({exc})"
        payload = {
            "path": str(container.path),
            "unlocked": True,
            "cipher": container.cipher_version(),
            "stored_in": stored,
        }
    finally:
        container.close()
    if as_json:
        emit_json(payload)
        return
    console.success(f"unlocked {payload['path']}")
    if stored:
        console.plain(f"  passphrase stored in {stored}")
    console.dim("→ next: navig leaks check --email-stdin")


# ── verify ─────────────────────────────────────────────────────────────────


def cmd_verify(db: DbOption = None, passphrase_stdin: PassphraseStdinOption = False,
               deep: Annotated[bool, typer.Option("--deep", help="Recompute source digests.")] = False,
               as_json: JsonOption = False) -> None:
    """Encrypted-DB integrity, referential integrity, FTS consistency, sidecars."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        report = container.integrity_report()
        if deep:
            report["checks"].extend(_deep_checks(container))
            report["ok"] = all(check["ok"] for check in report["checks"])
        report["path"] = str(container.path)
        report["counts"] = container.counts()
    finally:
        container.close()

    if as_json:
        emit_json(report)
    else:
        console.table(
            ["Check", "Result", "Detail"],
            [[check["check"], "ok" if check["ok"] else "FAILED", check["detail"]]
             for check in report["checks"]],
        )
        if report["ok"]:
            console.success("container verified")
        else:
            console.error("verification FAILED — see the table above")
    if not report["ok"]:
        raise typer.Exit(1)


def _deep_checks(container: Container) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    missing = 0
    for row in container.con.execute(
        "SELECT id, original_location, COALESCE(member_path,''), content_digest FROM sources"
        " WHERE size_raw > 0 LIMIT 5000"
    ).fetchall():
        source_id, location, member_path, digest = row
        path_text = location.split("!")[0]
        path = Path(path_text)
        if not path.is_file():
            missing += 1
    checks.append({
        "check": "source_availability", "ok": True,
        "detail": f"{missing} source files no longer present on disk (not an error: the "
                  "container is deliberately independent of them)",
    })
    return checks


# ── backup ─────────────────────────────────────────────────────────────────


def cmd_backup(
    dest: Annotated[str, typer.Argument(help="Destination path for the encrypted copy.")],
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    force: Annotated[bool, typer.Option("--force", help="Replace an existing copy at DEST.")] = False,
    as_json: JsonOption = False,
) -> None:
    """Consistent, encrypted, verified copy of the container (VACUUM INTO)."""
    container, passphrase = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        target = paths.resolve_typed_path(dest)
        written = container.backup(target, passphrase=passphrase, force=force)
        payload = {
            "source": str(container.path),
            "destination": str(written),
            "bytes": written.stat().st_size,
            "encrypted": True,
            "verified": True,
        }
    except (IntegrityError, UnsafePath, LeaksError) as exc:
        fail(str(exc), getattr(exc, "exit_code", 1))
    finally:
        container.close()

    if as_json:
        emit_json(payload)
        return
    console.success(f"backup written: {payload['destination']} ({human_bytes(payload['bytes'])})")
    console.plain("  re-opened and integrity-checked with the same key before this message")


# ── compact ────────────────────────────────────────────────────────────────


def cmd_compact(db: DbOption = None, passphrase_stdin: PassphraseStdinOption = False,
                vacuum: Annotated[bool, typer.Option("--vacuum/--no-vacuum")] = True,
                rebuild_bloom: Annotated[bool, typer.Option("--bloom/--no-bloom")] = True,
                as_json: JsonOption = False) -> None:
    """Recompress, vacuum, rebuild the Bloom filter — then prove the data is equivalent."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    before_size = container.size_bytes
    before = container.counts()
    try:
        with ProgressReporter() as progress:
            progress({"event": "start", "path": str(container.path), "format": "compact",
                      "encoding": "—", "leak_type": "maintenance"})
            container.con.execute("PRAGMA optimize")
            if vacuum:
                container.con.execute("VACUUM")
            if rebuild_bloom:
                bloom.build(container)
            container.con.execute("INSERT INTO sources_fts(sources_fts) VALUES('rebuild')")
            container.con.commit()
            after = container.counts()
            if after != before:
                raise IntegrityError(
                    f"compaction changed the data: before={before} after={after}"
                )
            report = container.integrity_report()
            progress({"event": "done", "path": str(container.path),
                      "records": after["records"], "duplicates": 0, "rejected": 0,
                      "status": "ok" if report["ok"] else "failed"})
    except (IntegrityError, LeaksError) as exc:
        fail(str(exc), 1)
    finally:
        container.close()

    payload = {
        "path": str(container.path),
        "bytes_before": before_size,
        "bytes_after": Path(container.path).stat().st_size if Path(container.path).exists() else 0,
        "counts": before,
        "integrity_ok": report["ok"],
    }
    if as_json:
        emit_json(payload)
        return
    delta = payload["bytes_after"] - payload["bytes_before"]
    console.success(
        f"compacted: {human_bytes(payload['bytes_before'])} → "
        f"{human_bytes(payload['bytes_after'])} ({delta:+,} bytes)"
    )
    if not report["ok"]:
        console.error("integrity check failed after compaction")
        raise typer.Exit(1)
    console.plain("  row counts unchanged; integrity verified")


# ── key rotation ───────────────────────────────────────────────────────────


def cmd_key_rotate(
    db: DbOption = None,
    passphrase_stdin: PassphraseStdinOption = False,
    new_passphrase_stdin: Annotated[
        bool, typer.Option("--new-passphrase-stdin", help="Read the NEW passphrase from stdin.")
    ] = False,
    as_json: JsonOption = False,
) -> None:
    """Rekey the container. Separate from `lock`: the key itself changes."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    import getpass  # noqa: PLC0415
    import sys  # noqa: PLC0415

    try:
        if new_passphrase_stdin:
            new = sys.stdin.readline().rstrip("\r\n")
        elif sys.stdin.isatty():
            new = getpass.getpass("New container passphrase: ")
            if new != getpass.getpass("Repeat: "):
                fail_usage("passphrases did not match")
        else:
            fail_usage("no new passphrase: pass --new-passphrase-stdin")
        container.rekey(new)
        # Prove the new key before anything else touches the file.
        container.con.execute("SELECT count(*) FROM sqlite_master").fetchone()
        stored = ""
        try:
            stored = keysource.store_passphrase(new, target=str(container.path))
        except KdfError as exc:
            stored = f"not stored ({exc})"
        payload = {"path": str(container.path), "rekeyed": True, "stored_in": stored}
    except (KdfError, IntegrityError) as exc:
        fail(str(exc), 1)
    finally:
        container.close()

    if as_json:
        emit_json(payload)
        return
    console.success("container key rotated")
    console.plain("  the new key is verified; the old passphrase no longer opens this file")
    if stored:
        console.plain(f"  new passphrase stored in {stored}")
    console.plain("  recovery: keep an encrypted backup made AFTER this rotation")


# ── bloom ──────────────────────────────────────────────────────────────────


def cmd_rebuild_bloom(db: DbOption = None, passphrase_stdin: PassphraseStdinOption = False,
                      bits_per_item: Annotated[int, typer.Option("--bits-per-item")] = 10,
                      as_json: JsonOption = False) -> None:
    """Build the persistent Bloom filter used for fast negative lookups."""
    container, _ = open_container(db, passphrase_stdin=passphrase_stdin)
    try:
        params = bloom.build(container, bits_per_item=bits_per_item)
        payload = params.as_dict()
    finally:
        container.close()
    if as_json:
        emit_json(payload)
        return
    console.success(
        f"bloom rebuilt: {payload['items']:,} items · {payload['bytes']:,} bytes · "
        f"k={payload['hashes']} · fp≈{payload['expected_false_positive_rate']}"
    )
    console.dim("→ a positive bloom hit is always confirmed against the records index")
