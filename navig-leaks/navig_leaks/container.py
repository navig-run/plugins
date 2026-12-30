"""The encrypted container — SQLCipher 4 through `sqlcipher3`, never home-made crypto.

WHY SQLCIPHER AND NOT "ENCRYPT THE COLUMNS MYSELF"
--------------------------------------------------
Page-level encryption with an authenticated HMAC per page is the only arrangement that
also protects indexes, FTS shadow tables, freelists and the WAL/journal. Column-level
AES over a SQLite file leaves the structure, the row count, the index keys and the
deleted rows in the clear, and gets the IV/nonce story wrong the first time somebody
adds an UPDATE. `sqlcipher3` ships the real library (4.19.0 verified on this build).

KEY > 256 000 PBKDF2 ROUNDS IS NOT NEGOTIABLE HERE
--------------------------------------------------
The passphrase is turned into a key by SQLCipher itself: PBKDF2-HMAC-SHA512, 256 000
iterations, a random 16-byte salt in the encrypted header (default mode, one file), or
Argon2id under `--kdf argon2id` (raw-key mode; the salt lives in `<db>.kdf` because it
is needed before the container can be opened).

WHAT THIS MODULE REFUSES TO DO
------------------------------
  * open a plaintext SQLite file and treat it as a container (header check);
  * continue after a wrong key or a failed HMAC (fail closed, `KdfError`/`IntegrityError`);
  * accept a passphrase as a process argument (the CLI reads stdin/prompt/key source);
  * report a live WAL database as "single file" — `close_clean()` checkpoints, and
    `backup()` refuses a container with live sidecars.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config as config_mod
from . import crypto, paths, schema
from .dbio import DB_ERRORS, IMPORT_ERROR, sqlcipher
from .errors import ContainerError, IntegrityError, KdfError, LockedError

SQLITE_MAGIC = b"SQLite format 3\x00"
DEFAULT_CIPHER_PAGE_SIZE = 4096
PBKDF2_ITERATIONS = 256_000
KDF_PBKDF2 = "pbkdf2"
KDF_ARGON2ID = "argon2id"

_META_SEARCH_KEY = "search_key"
_META_FORMAT = "format"
_META_KDF = "kdf"
_META_CREATED = "created_at"
_META_APP = "app_version"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _require_driver() -> None:
    if sqlcipher is None:  # pragma: no cover
        raise ContainerError(
            "sqlcipher3 is not installed ("
            f"{IMPORT_ERROR}). Install it with: pip install 'sqlcipher3>=0.6.4'"
        )


def _escape_pragma_passphrase(passphrase: str) -> str:
    """SQL-string escaping for `PRAGMA key = '…'`.

    SQLCipher accepts no bound parameter for PRAGMA key (verified: `PRAGMA key = ?`
    raises `OperationalError: near "?": syntax error`), so the passphrase is escaped as
    a SQLite string literal: a single quote is doubled. The passphrase is Unicode; it is
    passed through unchanged otherwise.
    """
    return passphrase.replace("'", "''")


def _is_plaintext_sqlite(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(16) == SQLITE_MAGIC
    except OSError:
        return False


class Container:
    """One open, keyed, verified connection to a breach container."""

    def __init__(self, path: Path, con: Any, *, kdf: str, search_key: bytes) -> None:
        self.path = path
        self._con = con
        self.kdf = kdf
        self._search_key = search_key
        self._key_locked = crypto.lock_memory(search_key)
        self._closed = False
        self._audit_buffer: list[tuple[bytes, str, str, int, str | None, str | None]] = []

    # ── construction ──────────────────────────────────────────────────────

    @classmethod
    def create(
        cls,
        path: Path,
        passphrase: str,
        *,
        kdf: str = KDF_PBKDF2,
        replace: bool = False,
    ) -> Container:
        """Create the container, apply the schema, and return it open."""
        _require_driver()
        if not passphrase:
            raise KdfError("a container needs a non-empty passphrase")
        reason = paths.unsafe_destination_reason(path)
        if reason:
            from .errors import UnsafePath  # noqa: PLC0415

            raise UnsafePath(reason)
        if path.exists():
            if path.stat().st_size > 0 and not replace:
                raise ContainerError(
                    f"{path} already exists and is not empty; pass --force only if you "
                    "intend to replace it (that destroys the previous corpus)"
                )
            for side in paths.sidecars(path):
                side.unlink(missing_ok=True)
            path.unlink(missing_ok=True)

        paths.ensure_parent(path)
        con = cls._connect(path)
        try:
            cls._apply_new_key(con, path, passphrase, kdf)
            # Force key derivation now: a wrong configuration fails here, not 10 s later.
            con.execute("SELECT count(*) FROM sqlite_master").fetchone()
            con.execute("PRAGMA journal_mode=DELETE")
            con.execute("PRAGMA synchronous=FULL")
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("PRAGMA temp_store=MEMORY")
            con.execute("PRAGMA cache_size=-65536")
            con.execute("PRAGMA mmap_size=0")

            version = schema.apply_migrations(con, now=_now())
            if version != schema.SCHEMA_VERSION:  # pragma: no cover - defensive
                raise ContainerError(f"schema landed at v{version}, expected v{schema.SCHEMA_VERSION}")

            search_key = crypto.new_search_key()
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                        (_META_SEARCH_KEY, search_key))
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                        (_META_FORMAT, f"sqlcipher/{kdf}/v1".encode()))
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                        (_META_KDF, kdf.encode()))
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                        (_META_CREATED, _now().encode()))
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                        (_META_APP, b"navig-leaks/0.2.0"))
            con.commit()
            _owner_only(path)
            return cls(path, con, kdf=kdf, search_key=search_key)
        except Exception:
            con.close()
            path.unlink(missing_ok=True)
            for side in paths.sidecars(path):
                side.unlink(missing_ok=True)
            raise

    @classmethod
    def open(cls, path: Path, passphrase: str) -> Container:
        """Open an existing container. Wrong key and wrong format both fail closed."""
        _require_driver()
        if not path.is_file():
            raise ContainerError(f"container not found: {path}")
        if _is_plaintext_sqlite(path):
            raise IntegrityError(
                f"{path} is a PLAINTEXT SQLite file, not a NAVIG LEAKS container. "
                "Refusing to use it — the corpus would sit unencrypted on disk."
            )
        if not passphrase:
            raise KdfError("a container needs a non-empty passphrase")

        sidecar = paths.kdf_sidecar(path)
        pending = _pending_sidecar(path)
        try:
            return cls._open_with(path, passphrase, sidecar)
        except KdfError:
            if not pending.is_file():
                raise
            # A rekey was cut short after the key changed: the new salt is still beside it.
            try:
                opened = cls._open_with(path, passphrase, pending)
            except KdfError:
                opened = None
            if opened is None:
                raise
        os.replace(pending, sidecar)
        return opened

    @classmethod
    def _open_with(cls, path: Path, passphrase: str, sidecar: Path) -> Container:
        kdf = KDF_PBKDF2
        if sidecar.is_file():
            kdf = json.loads(sidecar.read_text("utf-8")).get("kdf", KDF_ARGON2ID)

        con = cls._connect(path)
        try:
            cls._apply_existing_key(con, path, passphrase, kdf, sidecar)
            con.execute("SELECT count(*) FROM sqlite_master").fetchone()
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("PRAGMA temp_store=MEMORY")
            con.execute("PRAGMA cache_size=-65536")
            con.execute("PRAGMA mmap_size=0")
            con.execute("PRAGMA synchronous=FULL")

            version = schema.schema_version(con)
            if version > schema.SCHEMA_VERSION:
                raise ContainerError(
                    f"container schema v{version} is newer than this build "
                    f"(v{schema.SCHEMA_VERSION}); upgrade the plugin"
                )
            if version < schema.SCHEMA_VERSION:
                schema.apply_migrations(con, now=_now())

            row = con.execute("SELECT value FROM meta WHERE key=?", (_META_SEARCH_KEY,)).fetchone()
            if not row:
                raise IntegrityError("container has no search key; it is not a NAVIG LEAKS container")
            search_key = bytes(row[0])
            if len(search_key) != crypto.SEARCH_KEY_BYTES:
                raise IntegrityError("container search key is the wrong length")
            return cls(path, con, kdf=kdf, search_key=search_key)
        except DB_ERRORS as exc:
            con.close()
            if _is_plaintext_sqlite(path):
                raise IntegrityError(
                    f"{path} is a plaintext SQLite file, not an encrypted container"
                ) from exc
            raise KdfError(
                "could not open the container: wrong passphrase, or the file is not a "
                f"NAVIG LEAKS container ({exc})"
            ) from exc
        except Exception:
            con.close()
            raise

    # ── connection plumbing ───────────────────────────────────────────────

    @staticmethod
    def _connect(path: Path) -> Any:
        # check_same_thread=False because the ingest pipeline hands the connection to a
        # single writer thread. It is still touched by exactly one thread at a time — the
        # WriterActor in ingest.py — never concurrently. sqlite3's default guard would
        # refuse the hand-off outright.
        con = sqlcipher.connect(
            str(path), timeout=30.0, isolation_level=None, check_same_thread=False
        )
        con.create_function("leaks_hmac_eq", 2, lambda a, b: int(bytes(a) == bytes(b)))
        return con

    @staticmethod
    def _apply_new_key(con: Any, path: Path, passphrase: str, kdf: str) -> None:
        con.execute(f"PRAGMA cipher_page_size={DEFAULT_CIPHER_PAGE_SIZE}")
        if kdf == KDF_ARGON2ID:
            salt = crypto.new_salt()
            params = crypto.argon2_params()
            raw = crypto.derive_argon2id_key(passphrase.encode("utf-8"), salt, **params)
            con.execute(f"PRAGMA key = \"x'{raw.hex()}'\"")
            sidecar = paths.kdf_sidecar(path)
            sidecar.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "kdf": KDF_ARGON2ID,
                        "salt": salt.hex(),
                        "params": params,
                        "note": "salt+params only; no key material is stored here",
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            _owner_only(sidecar)
        else:
            con.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512")
            con.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512")
            con.execute(f"PRAGMA cipher_kdf_iter = {PBKDF2_ITERATIONS}")
            con.execute(f"PRAGMA key = '{_escape_pragma_passphrase(passphrase)}'")

    @staticmethod
    def _apply_existing_key(con: Any, path: Path, passphrase: str, kdf: str, sidecar: Path) -> None:
        con.execute(f"PRAGMA cipher_page_size={DEFAULT_CIPHER_PAGE_SIZE}")
        if kdf == KDF_ARGON2ID:
            if not sidecar.is_file():
                raise KdfError(
                    f"{path} was created with Argon2id but {sidecar.name} is missing; "
                    "the salt cannot be recovered without it"
                )
            data = json.loads(sidecar.read_text("utf-8"))
            salt = bytes.fromhex(data["salt"])
            params = {k: int(v) for k, v in (data.get("params") or {}).items()}
            raw = crypto.derive_argon2id_key(passphrase.encode("utf-8"), salt, **params)
            con.execute(f"PRAGMA key = \"x'{raw.hex()}'\"")
        else:
            con.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512")
            con.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512")
            con.execute(f"PRAGMA cipher_kdf_iter = {PBKDF2_ITERATIONS}")
            con.execute(f"PRAGMA key = '{_escape_pragma_passphrase(passphrase)}'")

    # ── accessors ─────────────────────────────────────────────────────────

    @property
    def con(self) -> Any:
        if self._closed:
            raise LockedError("the container is closed")
        return self._con

    @property
    def search_key(self) -> bytes:
        if self._closed:
            raise LockedError("the container is closed")
        return self._search_key

    def require_open(self) -> None:
        _ = self.con  # raises LockedError

    @property
    def key_locked(self) -> bool:
        """True when the search key's pages are locked out of the page file."""
        return bool(getattr(self, "_key_locked", False))

    def cipher_version(self) -> str:
        row = self.con.execute("PRAGMA cipher_version").fetchone()
        return str(row[0]) if row and row[0] else "unknown"

    def meta_get(self, key: str) -> bytes | None:
        row = self.con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return bytes(row[0]) if row else None

    def meta_set(self, key: str, value: bytes) -> None:
        self.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", (key, value))
        self.con.commit()

    # ── audit ─────────────────────────────────────────────────────────────

    def audit(self, action: str, query_text: str | None, *, result_count: int = 0,
              actor: str | None = None, detail: str | None = None, enabled: bool = True) -> None:
        """Record that a query happened. The query TEXT is never stored — only a
        keyed fingerprint, so the audit trail cannot be read back as a search history."""
        if not enabled:
            return
        fp = crypto.query_fingerprint(self.search_key, query_text or action)
        # Buffered on purpose. With synchronous=FULL every commit is an fsync, and an
        # fsync per lookup made `check` cost ~11 ms of which ~10 ms was the audit write.
        # Losing the last few dozen audit rows in a crash is an acceptable trade for a
        # lookup that answers in a millisecond; the buffer flushes on close() and at 64.
        self._audit_buffer.append((fp, action, _now(), int(result_count), actor or _actor(), detail))
        if len(self._audit_buffer) >= 64:
            self._flush_audit()

    def _flush_audit(self) -> None:
        if not self._audit_buffer or self._closed:
            return
        pending, self._audit_buffer = self._audit_buffer, []
        try:
            self.con.executemany(
                "INSERT INTO audit(query_fingerprint, action, timestamp, result_count, actor, detail)"
                " VALUES (?,?,?,?,?,?)",
                pending,
            )
            self.con.commit()
        except DB_ERRORS:
            # An audit write must never take the command down with it, but it must be
            # visible in the log (never in the user's result output).
            import logging  # noqa: PLC0415

            logging.getLogger(__name__).warning("audit write failed; the query still ran")

    # ── integrity, backup, rekey ──────────────────────────────────────────

    def integrity_report(self) -> dict[str, Any]:
        """Full check. Expensive on a large corpus — this is what `verify` runs."""
        report: dict[str, Any] = {"path": str(self.path), "ok": True, "checks": []}

        def add(name: str, ok: bool, detail: str = "") -> None:
            report["checks"].append({"check": name, "ok": ok, "detail": detail})
            report["ok"] = report["ok"] and ok

        cipher = self.cipher_version()
        add("encryption", cipher != "unknown", f"SQLCipher {cipher}")

        try:
            rows = self.con.execute("PRAGMA cipher_integrity_check").fetchall()
            add("cipher_integrity", not rows, "; ".join(str(r[0]) for r in rows[:5]))
        except DB_ERRORS as exc:
            add("cipher_integrity", False, str(exc))

        try:
            quick = self.con.execute("PRAGMA quick_check").fetchall()
            add("sqlite_quick_check", quick == [("ok",)], str(quick[:3]))
        except DB_ERRORS as exc:
            add("sqlite_quick_check", False, str(exc))

        try:
            fk = self.con.execute("PRAGMA foreign_key_check").fetchall()
            add("foreign_keys", not fk, f"{len(fk)} violations")
        except DB_ERRORS as exc:
            add("foreign_keys", False, str(exc))

        missing = list(schema.missing_tables(self.con))
        add("schema", not missing, "missing: " + ", ".join(missing) if missing else "all tables present")

        version = schema.schema_version(self.con)
        add("schema_version", version == schema.SCHEMA_VERSION, f"v{version}")

        # Referential sanity beyond the FK pragma: orphaned occurrences, records with
        # no occurrence at all, sources claiming records they do not own.
        orphans = self.con.execute(
            "SELECT COUNT(*) FROM records r WHERE NOT EXISTS"
            " (SELECT 1 FROM occurrences o WHERE o.record_id = r.id)"
        ).fetchone()[0]
        add("records_have_occurrences", orphans == 0, f"{orphans} orphaned records")

        bad_sources = self.con.execute(
            "SELECT COUNT(*) FROM sources s WHERE s.ingest_status='completed' AND s.record_count=0"
        ).fetchone()[0]
        add("source_record_counts", True, f"{bad_sources} completed sources with zero records")

        # FTS consistency: an external-content FTS5 table can drift after a bulk load.
        try:
            self.con.execute("INSERT INTO sources_fts(sources_fts) VALUES('integrity-check')")
            add("fts_integrity", True, "")
        except DB_ERRORS as exc:
            add("fts_integrity", False, str(exc))

        sidecars = paths.live_sidecars(self.path)
        add("single_artifact", not sidecars,
            "live sidecars: " + ", ".join(s.name for s in sidecars) if sidecars else "no sidecars")

        return report

    def backup(self, dest: Path, *, passphrase: str | None = None, force: bool = False) -> Path:
        """A consistent encrypted copy. Refuses to copy a container with live sidecars.

        An existing *dest* is refused unless *force*, and even then it is replaced only
        after the new copy is written and proven.

        When *passphrase* is supplied the copy is re-opened and integrity-checked before
        this method returns; without it the copy is checked structurally (ciphertext
        header, page count, size) and the caller is told verification is pending.
        """
        live = paths.live_sidecars(self.path)
        if live:
            raise IntegrityError(
                "refusing to back up a container with live sidecars ("
                + ", ".join(p.name for p in live)
                + "); run `lock` first so the copy is a complete state"
            )
        reason = paths.unsafe_destination_reason(dest)
        if reason:
            from .errors import UnsafePath  # noqa: PLC0415

            raise UnsafePath(reason)
        refusal = paths.overwrite_reason(dest, self.path, force=force)
        if refusal:
            from .errors import UnsafePath  # noqa: PLC0415

            raise UnsafePath(refusal)
        paths.ensure_parent(dest)
        made = dest.with_name(f"{dest.name}.partial-{os.getpid()}")
        made_salt, dest_salt = paths.kdf_sidecar(made), paths.kdf_sidecar(dest)
        try:
            self._write_copy(made, passphrase)
        except BaseException:
            for leftover in (made, made_salt, *paths.sidecars(made)):
                leftover.unlink(missing_ok=True)
            raise
        # Past this point nothing is cleaned up on failure: the proven copy stays on disk.
        if made_salt.is_file():
            os.replace(made_salt, dest_salt)
            os.replace(made, dest)
        else:
            os.replace(made, dest)
            dest_salt.unlink(missing_ok=True)  # belonged to the copy just replaced
        return dest

    def _write_copy(self, dest: Path, passphrase: str | None) -> None:
        """Write the encrypted copy at the unused path *dest* and prove it."""
        # VACUUM INTO is the one copy that is atomic AND inherits the connection's encryption.
        literal = str(dest).replace("'", "''")
        try:
            self.con.execute(f"VACUUM INTO '{literal}'")
        except DB_ERRORS as exc:
            raise ContainerError(f"backup to {dest} failed: {exc}") from exc
        if paths.kdf_sidecar(self.path).is_file():
            paths.kdf_sidecar(dest).write_text(
                paths.kdf_sidecar(self.path).read_text("utf-8"), encoding="utf-8"
            )
            _owner_only(paths.kdf_sidecar(dest))
        _owner_only(dest)

        # Prove the copy before declaring success.
        if passphrase:
            check = Container.open(dest, passphrase)
            try:
                if check.con.execute("PRAGMA cipher_integrity_check").fetchall():
                    raise IntegrityError(f"backup at {dest} failed its cipher integrity check")
                if check.counts()["records"] != self.counts()["records"]:
                    raise IntegrityError(f"backup at {dest} does not hold the same record count")
            finally:
                check.close(clean=False)
        else:
            if _is_plaintext_sqlite(dest):
                raise IntegrityError(f"backup at {dest} is not encrypted")
            if dest.stat().st_size < self.path.stat().st_size // 2:
                raise IntegrityError(f"backup at {dest} is implausibly small")

    def rekey(self, new_passphrase: str) -> None:
        """Rotate the container key. Locking and rekeying are different operations."""
        if not new_passphrase:
            raise KdfError("refusing to rekey to an empty passphrase")
        if len(new_passphrase) < 8:
            raise KdfError("refusing to rekey to a passphrase shorter than 8 characters")
        if self.kdf == KDF_ARGON2ID:
            salt = crypto.new_salt()
            params = crypto.argon2_params()
            raw = crypto.derive_argon2id_key(new_passphrase.encode("utf-8"), salt, **params)
            # The new salt reaches the disk before the key changes. Losing it afterwards would
            # lock the container for good; `open` picks the pending file up if this is cut short.
            pending = _pending_sidecar(self.path)
            with open(pending, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "kdf": KDF_ARGON2ID, "salt": salt.hex(), "params": params},
                          fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            _owner_only(pending)
            self.con.execute(f"PRAGMA rekey = \"x'{raw.hex()}'\"")
            os.replace(pending, paths.kdf_sidecar(self.path))
        else:
            escaped = _escape_pragma_passphrase(new_passphrase)
            self.con.execute(f"PRAGMA rekey = '{escaped}'")
        self.con.execute("SELECT count(*) FROM sqlite_master").fetchone()

    # ── shutdown ──────────────────────────────────────────────────────────

    def close(self, *, clean: bool = True) -> None:
        if self._closed:
            return
        try:
            if clean:
                self._flush_audit()
                self._con.execute("PRAGMA optimize")
                self._con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                try:
                    self._con.execute("PRAGMA journal_mode=DELETE")
                except DB_ERRORS:
                    pass
        except DB_ERRORS:
            pass
        finally:
            self._con.close()
            self._closed = True
            crypto.unlock_memory(self._search_key)
            self._search_key = b""
            self._key_locked = False
        if clean:
            for side in paths.sidecars(self.path):
                try:
                    if side.exists() and side.stat().st_size == 0:
                        side.unlink()
                except OSError:
                    pass

    def __enter__(self) -> Container:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ── convenience ───────────────────────────────────────────────────────

    @property
    def size_bytes(self) -> int:
        return self.path.stat().st_size if self.path.exists() else 0

    def counts(self) -> dict[str, int]:
        def one(sql: str) -> int:
            return int(self.con.execute(sql).fetchone()[0])

        return {
            "sources": one("SELECT COUNT(*) FROM sources"),
            "sources_completed": one("SELECT COUNT(*) FROM sources WHERE ingest_status='completed'"),
            "records": one("SELECT COUNT(*) FROM records"),
            "occurrences": one("SELECT COUNT(*) FROM occurrences"),
            "domains": one("SELECT COUNT(*) FROM domains"),
            "attributes": one("SELECT COUNT(*) FROM attributes"),
            "jobs": one("SELECT COUNT(*) FROM jobs"),
            "findings": one("SELECT COUNT(*) FROM findings"),
        }


def _actor() -> str:
    return os.environ.get("NAVIG_LEAKS_ACTOR") or os.environ.get("USERNAME") or os.environ.get("USER") or "local"


def _pending_sidecar(path: Path) -> Path:
    sidecar = paths.kdf_sidecar(path)
    return sidecar.with_name(sidecar.name + ".new")


def _owner_only(path: Path) -> None:
    config_mod._owner_only(path)  # noqa: SLF001 - one implementation, deliberately


def open_from_config(db: Path | None = None, *, passphrase: str) -> Container:
    """Small helper the CLI and API share."""
    cfg = config_mod.Config.load_from_env_or_default()
    target = db or paths.resolve_db_path(None, cfg.storage.db_path)
    return Container.open(target, passphrase)


def timestamp_now() -> str:
    return _now()


def epoch_now() -> int:
    return int(time.time())
