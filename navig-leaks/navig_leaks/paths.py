"""Where the container and its config live, and which destinations are refused.

Precedence, highest first (spec §11):
  1. command-line flag
  2. environment: NAVIG_LEAKS_DB / NAVIG_LEAKS_CONFIG
  3. ~/.navig/leaks/config.toml
  4. default ~/.navig/leaks/leaks.csdb

A typed relative path is anchored where the operator typed it, not where the process
happens to sit. Inside navig, main.py chdirs into the active space before the command
runs and stashes the real directory in NAVIG_INVOCATION_CWD — resolving a typed
`--db leaks.csdb` against the process cwd would silently name a file in the space.
"""

from __future__ import annotations

import os
from pathlib import Path

APP_DIR_NAME = "leaks"
DB_FILENAME = "leaks.csdb"
CONFIG_FILENAME = "config.toml"

# Directory names that are served statically by common web stacks. A corpus inside one
# is one misconfigured route away from being downloadable, so init refuses it outright
# (spec §13). Matched as a path segment, case-insensitively.
_WEB_ROOT_SEGMENTS = frozenset(
    {"public", "public_html", "dist", "static", "assets", "www", "wwwroot",
     "htdocs", "webroot", "site", "build", "out"}
)

# Windows device names: `CON`, `NUL`, `LPT1`, … A file called `nul.csdb` is not a file.
_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def navig_home() -> Path:
    """The NAVIG state root. Honours NAVIG_HOME the way core's paths module does."""
    raw = os.environ.get("NAVIG_HOME")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".navig"


def app_dir() -> Path:
    return navig_home() / APP_DIR_NAME


def default_db_path() -> Path:
    return app_dir() / DB_FILENAME


def config_path() -> Path:
    raw = os.environ.get("NAVIG_LEAKS_CONFIG")
    if raw:
        return Path(raw).expanduser()
    return app_dir() / CONFIG_FILENAME


def invocation_cwd() -> Path:
    """The directory the operator was in when they typed the command."""
    return Path(os.environ.get("NAVIG_INVOCATION_CWD") or Path.cwd())


def resolve_typed_path(value: str | os.PathLike[str]) -> Path:
    """A path the operator typed: absolute stays absolute, relative anchors at the
    invocation cwd (never at a space the process chdir'd into)."""
    p = Path(value).expanduser()
    if p.is_absolute():
        return p
    return invocation_cwd() / p


def resolve_db_path(cli_value: str | None, config_db_path: str | None) -> Path:
    """Apply the documented precedence and return an absolute path."""
    if cli_value:
        return resolve_typed_path(cli_value).resolve()
    env = os.environ.get("NAVIG_LEAKS_DB")
    if env:
        return resolve_typed_path(env).resolve()
    if config_db_path:
        return resolve_typed_path(config_db_path).resolve()
    return default_db_path().resolve()


def unsafe_destination_reason(path: Path) -> str | None:
    """Why this destination is refused, or None when it is acceptable."""
    resolved = path.expanduser()
    parts = [p.lower() for p in resolved.parts]
    for segment in parts:
        if segment in _WEB_ROOT_SEGMENTS:
            return (
                f"refusing {resolved}: '{segment}' is a statically served web directory. "
                "A breach container inside a web root is one route rule from being public."
            )
    stem = resolved.stem.lower().split(".")[0]
    if stem in _RESERVED_STEMS:
        return f"refusing {resolved}: '{stem}' is a reserved Windows device name."
    if resolved.exists() and resolved.is_dir():
        return f"refusing {resolved}: it is a directory, not a container path."
    return None


def ensure_parent(path: Path) -> None:
    """Create the parent directory owner-only (0700) — the container is created inside it."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        # Windows has no POSIX mode bits; ACLs are applied by set_owner_only_file_permissions.
        pass


def sidecars(path: Path) -> list[Path]:
    """The files SQLite may hold beside the container while it is open.

    A WAL container is NOT single-file while a connection is open. `close_clean()`
    checkpoints and converts back, and `verify`/`backup` refuse a live WAL rather than
    copying a half-written state (spec §4 — correct the single-file claim).
    """
    p = str(path)
    return [Path(p + "-wal"), Path(p + "-shm"), Path(p + "-journal")]


def live_sidecars(path: Path) -> list[Path]:
    """Sidecars that currently exist and are non-empty."""
    return [s for s in sidecars(path) if s.exists() and s.stat().st_size > 0]


def overwrite_reason(target: Path, container: Path, *, force: bool = False) -> str | None:
    """Why *target* must not be written, or ``None``. The container itself is never a target."""
    own = [container, kdf_sidecar(container), *sidecars(container)]
    if any(os.path.normcase(target.resolve()) == os.path.normcase(p.resolve()) for p in own) or (
        target.exists() and container.exists() and os.path.samefile(target, container)
    ):
        return f"{target} belongs to the open container; choose another file"
    if force:
        return None
    for existing in (target, kdf_sidecar(target)):
        if existing.exists():
            return f"{existing} already exists; choose another name or use --force to replace it"
    return None


def kdf_sidecar(path: Path) -> Path:
    """Argon2id salt/params live here because they are needed BEFORE the container opens.

    Only the opt-in `--kdf argon2id` mode uses it; the default PBKDF2-HMAC-SHA512 mode
    keeps its salt in the encrypted header and is genuinely one file.
    """
    return path.with_suffix(path.suffix + ".kdf")
