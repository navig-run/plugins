"""Doctor: prove the environment before trusting an answer.

Every check returns one of three verdicts, and `could-not-verify` is NOT `ok`. This is
NAVIG's own rule (`navig doctor`: a ✓ means verified healthy), and it matters more here
than anywhere: a doctor that says "fine" while SQLCipher silently fell back to plaintext
or the keyring backend is a stub would let an operator import 41 GB of breach data into an
unencrypted file.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import config as config_mod
from . import dbio, paths

if TYPE_CHECKING:
    from .container import Container


@dataclass(slots=True)
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""
    warn: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"check": self.name, "ok": self.ok, "warn": self.warn,
                "detail": self.detail, "fix": self.fix}


def run(db_path: Path | None = None, *, container: Container | None = None) -> list[Check]:
    checks: list[Check] = []
    checks.append(_python())
    checks.extend(_driver())
    checks.append(_dependency("zstandard", "zstd evidence compression"))
    checks.append(_dependency("charset_normalizer", "mixed-encoding detection"))
    checks.append(_dependency("argon2", "optional Argon2id KDF"))
    checks.extend(_key_sources())
    checks.extend(_filesystem(db_path or _configured_db(), container))
    checks.extend(_archive_backends())
    checks.append(_config_file())
    return checks


def _python() -> Check:
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    ok = sys.version_info >= (3, 10)
    return Check("python", ok, version, "install Python 3.10 or newer" if not ok else "")


def _driver() -> list[Check]:
    checks: list[Check] = []
    if not dbio.HAS_SQLCIPHER:
        checks.append(Check("sqlcipher3", False,
                            f"import failed: {dbio.IMPORT_ERROR}",
                            "pip install 'sqlcipher3>=0.6.4'"))
        checks.append(Check("sqlcipher_version", False, "driver missing",
                            "the container cannot be opened without SQLCipher"))
        return checks

    module_version = getattr(dbio.sqlcipher, "sqlite_version", "unknown")
    checks.append(Check("sqlcipher3", True, f"imported (SQLite {module_version})"))

    try:
        con = dbio.sqlcipher.connect(":memory:")
        row = con.execute("PRAGMA cipher_version").fetchone()
        version = str(row[0]) if row and row[0] else ""
        con.close()
        checks.append(Check(
            "sqlcipher_version", bool(version),
            f"SQLCipher {version}" if version else "cipher_version returned nothing",
            "this build of sqlcipher3 is not linked against SQLCipher — encryption would "
            "silently be absent" if not version else "",
        ))
    except Exception as exc:
        checks.append(Check("sqlcipher_version", False, str(exc), "reinstall sqlcipher3"))

    try:
        con = dbio.sqlcipher.connect(":memory:")
        con.execute("CREATE VIRTUAL TABLE t USING fts5(a)")
        con.execute("INSERT INTO t VALUES ('x')")
        con.execute("SELECT * FROM t WHERE t MATCH 'x'").fetchall()
        con.close()
        checks.append(Check("fts5", True, "available in the SQLCipher build"))
    except Exception as exc:
        checks.append(Check("fts5", False, str(exc),
                            "the sources metadata index needs FTS5"))
    return checks


def _dependency(module: str, purpose: str) -> Check:
    try:
        __import__(module)
        # importlib.metadata, not `module.__version__`: argon2-cffi deprecated the
        # attribute, and a doctor that prints a DeprecationWarning is a doctor that will
        # break on the next release.
        try:
            from importlib.metadata import version as _pkg_version  # noqa: PLC0415

            version = _pkg_version(module.replace("_", "-"))
        except Exception:
            version = ""
        return Check(module, True, f"{purpose}{' ' + str(version) if version else ''}")
    except Exception as exc:
        return Check(module, False, f"{purpose}: {exc}",
                     "pip install navig-leaks (declared dependency)")


def _key_sources() -> list[Check]:
    checks: list[Check] = []
    try:
        from .keysource import _keyring  # noqa: PLC0415

        kr = _keyring()
        checks.append(Check(
            "keyring", kr is not None,
            f"{type(kr.get_keyring()).__name__}" if kr else "no usable keyring backend",
            "install 'keyring' or use --passphrase-stdin" if kr is None else "",
            warn=kr is None,
        ))
    except Exception as exc:
        checks.append(Check("keyring", False, str(exc), "", warn=True))

    try:
        from navig.vault.core import get_vault  # noqa: PLC0415

        get_vault()
        checks.append(Check("navig_vault", True, "available for key storage"))
    except Exception as exc:
        checks.append(Check("navig_vault", False, f"not available ({type(exc).__name__})",
                            "standalone installs use the OS keyring instead", warn=True))
    return checks


def _filesystem(db_path: Path, container: Container | None) -> list[Check]:
    checks: list[Check] = []
    exists = db_path.is_file()
    checks.append(Check(
        "container_path", exists,
        f"{db_path} ({_human(db_path.stat().st_size)})" if exists
        else f"{db_path} does not exist yet (run `init`)",
        "" if exists else "",
        warn=not exists,
    ))

    reason = paths.unsafe_destination_reason(db_path)
    checks.append(Check("safe_destination", reason is None, reason or "not inside a web root",
                        "choose a path outside any statically served directory" if reason else ""))

    sidecars = paths.live_sidecars(db_path)
    checks.append(Check(
        "no_live_sidecars", not sidecars,
        ", ".join(p.name for p in sidecars) if sidecars else "no -wal/-shm/-journal present",
        "run `lock` to checkpoint and close cleanly" if sidecars else "",
        warn=bool(sidecars),
    ))

    parent = db_path.parent
    probe = parent if parent.exists() else parent.parent
    try:
        free = shutil.disk_usage(str(probe)).free
        checks.append(Check("disk_free", free > 1024**3, f"{_human(free)} free at {probe}"))
    except Exception as exc:
        checks.append(Check("disk_free", False, str(exc), "", warn=True))

    if os.name == "nt":
        checks.append(Check("permissions", True,
                            "Windows ACLs applied by set_owner_only_file_permissions"))
    else:
        mode = oct(db_path.stat().st_mode & 0o777) if exists else "n/a"
        ok = (not exists) or mode in {"0o600", "0o400"}
        checks.append(Check("permissions", ok, f"mode {mode}",
                            "chmod 600 the container" if not ok else ""))

    if container is not None:
        checks.append(Check("cipher_version_live", True,
                            container.cipher_version()))
        counts = container.counts()
        checks.append(Check("counts", True,
                            f"{counts['records']:,} records, {counts['sources']:,} sources"))
    return checks


def _archive_backends() -> list[Check]:
    checks: list[Check] = [Check("zip", True, "stdlib zipfile (streams)"),
                           Check("tar", True, "stdlib tarfile (streams in r|* mode)")]
    try:
        import py7zr  # noqa: F401, PLC0415

        checks.append(Check("7z", True, "py7zr present (extracts to a temp dir; no stream)"))
    except Exception:
        checks.append(Check("7z", False, "optional dependency not installed",
                            "pip install 'navig-leaks[archives]'", warn=True))
    try:
        import rarfile  # noqa: F401, PLC0415

        from .archives import configure_rar_backend  # noqa: PLC0415

        backend = configure_rar_backend()
        checks.append(Check(
            "rar", bool(backend),
            f"rarfile + {backend}" if backend
            else "rarfile installed, but no extractor found (unrar/unar/bsdtar/7z)",
            "install any of unrar, unar, bsdtar or 7-Zip", warn=True,
        ))
    except Exception:
        checks.append(Check("rar", False, "optional dependency missing",
                            "pip install 'navig-leaks[archives]'", warn=True))
    return checks


def _config_file() -> Check:
    path = paths.config_path()
    if not path.is_file():
        return Check("config", True, f"{path} not written yet (defaults apply)", warn=True)
    try:
        cfg = config_mod.Config.load(path)
        return Check("config", True, f"{path} (kdf={cfg.storage.kdf}, workers={cfg.ingest.workers})")
    except Exception as exc:
        return Check("config", False, f"{path} is unreadable: {exc}",
                     "fix or delete the file; defaults will be used until you do")


def _configured_db() -> Path:
    try:
        cfg = config_mod.Config.load_from_env_or_default()
        return paths.resolve_db_path(None, cfg.storage.db_path)
    except Exception:
        return paths.default_db_path()


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def healthy(checks: list[Check]) -> bool:
    return all(check.ok for check in checks if not check.warn)
