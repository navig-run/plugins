"""config.toml — defaults, load, save. Precedence is applied in paths.resolve_db_path.

The file is written owner-only. It NEVER holds a passphrase or a key: only where the
key source lives ([security] keyring) and non-secret tuning.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import paths

if sys.version_info >= (3, 11):  # pragma: no cover - version branch
    import tomllib
else:  # pragma: no cover - py3.10
    import tomli as tomllib  # type: ignore[no-redef]

CONFIG_VERSION = 1

DEFAULT_CONFIG_TOML = """\
# NAVIG LEAKS configuration. Written owner-only; contains no secret material.
version = 1

[storage]
# Absolute path, or relative to where you type the command.
db_path = "{db_path}"
cipher = "sqlcipher"
# "pbkdf2" (default, salt in the encrypted header, one file) or "argon2id"
# (raw key + <db>.kdf sidecar holding only the salt and cost parameters).
kdf = "pbkdf2"
page_size = 4096
zstd_dictionary = ""

[ingest]
workers = 1
batch_size = 20000
max_member_bytes = 2147483648
max_archive_depth = 2
max_archive_entries = 200000
max_compression_ratio = 200
keep_evidence = true
checkpoint_every = 20000

[search]
default_limit = 50
max_limit = 5000
redact_by_default = true

[security]
keyring = "os"
audit_queries = true
"""


@dataclass(slots=True)
class StorageConfig:
    db_path: str = ""
    cipher: str = "sqlcipher"
    kdf: str = "pbkdf2"
    page_size: int = 4096
    zstd_dictionary: str = ""


@dataclass(slots=True)
class IngestConfig:
    workers: int = 1
    batch_size: int = 20000
    max_member_bytes: int = 2 * 1024**3
    max_archive_depth: int = 2
    max_archive_entries: int = 200_000
    max_compression_ratio: int = 200
    keep_evidence: bool = True
    checkpoint_every: int = 20_000


@dataclass(slots=True)
class SearchConfig:
    default_limit: int = 50
    max_limit: int = 5000
    redact_by_default: bool = True


@dataclass(slots=True)
class SecurityConfig:
    keyring: str = "os"
    audit_queries: bool = True


@dataclass(slots=True)
class Config:
    version: int = CONFIG_VERSION
    storage: StorageConfig = field(default_factory=StorageConfig)
    ingest: IngestConfig = field(default_factory=IngestConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)
    path: Path | None = None

    # ── load / save ───────────────────────────────────────────────────────

    @classmethod
    def load(cls, path: Path | None = None) -> Config:
        cfg_path = path or paths.config_path()
        cfg = cls(path=cfg_path)
        if not cfg_path.is_file():
            cfg.storage.db_path = str(paths.default_db_path())
            return cfg
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        cfg.version = int(data.get("version", CONFIG_VERSION))
        cfg.storage = _section(StorageConfig, data.get("storage"))
        cfg.ingest = _section(IngestConfig, data.get("ingest"))
        cfg.search = _section(SearchConfig, data.get("search"))
        cfg.security = _section(SecurityConfig, data.get("security"))
        if not cfg.storage.db_path:
            cfg.storage.db_path = str(paths.default_db_path())
        return cfg

    @classmethod
    def load_from_env_or_default(cls) -> Config:
        raw = os.environ.get("NAVIG_LEAKS_CONFIG")
        return cls.load(Path(raw).expanduser() if raw else None)

    def save(self, path: Path | None = None) -> Path:
        target = path or self.path or paths.config_path()
        paths.ensure_parent(target)
        lines: list[str] = [f"version = {CONFIG_VERSION}", ""]
        for name in ("storage", "ingest", "search", "security"):
            section = getattr(self, name)
            lines.append(f"[{name}]")
            for key, value in _as_items(section):
                lines.append(f"{key} = {_toml_scalar(value)}")
            lines.append("")
        target.write_text("\n".join(lines), encoding="utf-8")
        _owner_only(target)
        return target


def _as_items(obj: Any) -> list[tuple[str, Any]]:
    if hasattr(obj, "__dataclass_fields__"):
        return [(k, getattr(obj, k)) for k in obj.__dataclass_fields__]
    return sorted(obj.items())


def _section(cls: type, data: dict[str, Any] | None) -> Any:
    data = data or {}
    kwargs: dict[str, Any] = {}
    for key, value in data.items():
        if key in getattr(cls, "__dataclass_fields__", {}):
            kwargs[key] = value
    return cls(**kwargs)


def _toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _owner_only(path: Path) -> None:
    try:
        from navig_sdk.host import set_owner_only_file_permissions  # noqa: PLC0415

        set_owner_only_file_permissions(path)
        return
    except Exception:  # pragma: no cover - standalone fallback
        pass
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - Windows without POSIX bits
        pass
