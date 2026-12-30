"""The project folder a broadcast pipeline acts on.

A workspace is declared, never assumed. ``<workspace>/channel.json`` carries a
``"broadcast"`` block: the channel handle, the posting hour and zone, the
rotation the calendar is built from, the copy templates that need live values,
and which of the workspace's own modules render what. Absent keys fall back to
the documented defaults below; a missing channel or rotation is a refusal, not
a guess, because a calendar invented from nothing posts the wrong thing.

The plugin imports the workspace's renderers from the workspace itself
(``attach``), so media, fonts and content never enter this repository. Modules
are re-imported on every attach: a second run in one process (tests, an API
caller) must see the file as it is now, and a module that does not exist in
this workspace must fail to import instead of resolving from the previous
fixture's directory still sitting on ``sys.path``.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

#: Where the pipeline looked before it lived here. Only used when nothing was
#: declared AND that folder still exists; every CLI verb documents --workspace.
LEGACY_WORKSPACE = Path(r"C:\studio\schema\promo\wave1")

#: Modules a workspace may hand us. Pruned on every attach (see module docstring).
KNOWN_MODULES = (
    "build", "live", "publish_kit", "transmission", "lore_texts", "episodes",
    "telegram_post", "navig_contract", "navig_bridge", "statement", "formats",
)

DEFAULTS: dict = {
    "channel": None,
    "timezone": "Europe/Paris",
    "hour": 10,
    "language": "en",
    "project_id": None,
    "campaign_id": None,
    "title_prefix": "channel",
    "state_dir": "out/telegram",
    "contracts_dir": "out/contracts",
    "rotation": [],
    "pinned": {},
    "texts": {},
    "modules": {
        "values": ["build", "live"],
        "publish": "publish_kit",
        "bulletin": "transmission",
        "lore": "lore_texts",
    },
    "banned_tokens": ["http://", "https://", "sign up", "signup"],
}

#: Directories this class put on ``sys.path``; pruned on the next attach.
_ATTACHED: list[str] = []


class WorkspaceError(RuntimeError):
    """A workspace that cannot be used — always a usage error, never a guess."""


@dataclass
class BroadcastWorkspace:
    """A resolved project workspace plus the paths every verb reads and writes."""

    path: Path
    config: dict = field(default_factory=dict)

    # ── construction ────────────────────────────────────────────────────────
    @classmethod
    def load(cls, path: str | Path) -> "BroadcastWorkspace":
        root = Path(path).expanduser().resolve()
        if not root.is_dir():
            raise WorkspaceError(f"workspace not found: {root}")
        cfg: dict = {}
        cfg_file = root / "channel.json"
        if cfg_file.is_file():
            try:
                raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise WorkspaceError(f"channel.json is not valid JSON: {exc}") from exc
            if isinstance(raw, dict):
                cfg = dict(raw.get("broadcast") or {})
        merged = dict(DEFAULTS)
        merged.update({k: v for k, v in cfg.items() if v is not None})
        return cls(path=root, config=merged)

    # ── declaration ─────────────────────────────────────────────────────────
    @property
    def channel(self) -> str:
        handle = str(self.config.get("channel") or "").strip()
        if not handle:
            raise WorkspaceError(
                f"{self.path / 'channel.json'} declares no broadcast.channel — "
                "add it (e.g. \"@sch8ma\"); nothing is posted to a guessed handle")
        return handle if handle.startswith("@") else "@" + handle

    @property
    def channel_url(self) -> str:
        return f"https://t.me/{self.channel.lstrip('@')}"

    @property
    def network_label(self) -> str:
        """How this channel is named on a review card and in a receipt."""
        return f"Telegram {self.channel}"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(str(self.config.get("timezone") or "Europe/Paris"))

    @property
    def hour(self) -> int:
        return int(self.config.get("hour") or 10)

    @property
    def language(self) -> str:
        return str(self.config.get("language") or "en")

    @property
    def project_id(self) -> str:
        return str(self.config.get("project_id") or self.path.name)

    @property
    def campaign_id(self) -> str:
        return str(self.config.get("campaign_id") or "broadcast")

    @property
    def title_prefix(self) -> str:
        return str(self.config.get("title_prefix") or "channel")

    @property
    def rotation(self) -> list[tuple[str, str]]:
        rows = self.config.get("rotation") or []
        out: list[tuple[str, str]] = []
        for row in rows:
            if isinstance(row, (list, tuple)) and len(row) == 2:
                out.append((str(row[0]), str(row[1])))
            elif isinstance(row, str) and "-" in row:
                kind, _, ref = row.partition("-")
                out.append((kind, ref))
            else:
                raise WorkspaceError(f"bad rotation entry in channel.json: {row!r}")
        return out

    @property
    def pinned(self) -> dict[str, tuple[str, str]]:
        raw = self.config.get("pinned") or {}
        out: dict[str, tuple[str, str]] = {}
        for day, row in raw.items():
            if isinstance(row, (list, tuple)) and len(row) == 2:
                out[str(day)] = (str(row[0]), str(row[1]))
        return out

    @property
    def texts(self) -> dict[str, str]:
        raw = self.config.get("texts") or {}
        return {str(k): str(v) for k, v in raw.items()}

    @property
    def banned_tokens(self) -> list[str]:
        return [str(t) for t in (self.config.get("banned_tokens") or [])]

    @property
    def modules(self) -> dict:
        raw = dict(DEFAULTS["modules"])
        raw.update({k: v for k, v in (self.config.get("modules") or {}).items() if v})
        return raw

    # ── paths ───────────────────────────────────────────────────────────────
    @property
    def out_dir(self) -> Path:
        return self.path / "out"

    @property
    def state_dir(self) -> Path:
        return self.path / str(self.config.get("state_dir") or "out/telegram")

    @property
    def contracts_dir(self) -> Path:
        return self.path / str(self.config.get("contracts_dir") or "out/contracts")

    @property
    def schedule_path(self) -> Path:
        return self.state_dir / "_schedule.json"

    @property
    def posted_path(self) -> Path:
        return self.state_dir / "_posted.jsonl"

    @property
    def pending_dir(self) -> Path:
        return self.state_dir / "_pending"

    @property
    def pending_current(self) -> Path:
        return self.pending_dir / "current.json"

    @property
    def queue_index_path(self) -> Path:
        return self.state_dir / "_queue.json"

    @property
    def log_path(self) -> Path:
        return self.state_dir / "_run.log"

    # ── the workspace's own modules ─────────────────────────────────────────
    def attach(self) -> None:
        """Put this workspace first on ``sys.path`` and drop cached modules."""
        global _ATTACHED
        root = str(self.path)
        names = set(KNOWN_MODULES)
        names.update(str(n) for n in self.modules.get("values") or [])
        for name in names:
            if name in sys.modules:
                sys.modules.pop(name, None)
        for old in _ATTACHED:
            if old != root and old in sys.path:
                sys.path.remove(old)
        if root not in sys.path:
            sys.path.insert(0, root)
        _ATTACHED = [root]

    def module(self, name: str):
        """Import ``name`` (e.g. ``publish_kit``) from this workspace, freshly."""
        self.attach()
        return importlib.import_module(name)

    def has_module(self, name: str) -> bool:
        return (self.path / f"{name}.py").is_file()

    def values(self) -> dict:
        """Live values a caption template is formatted with.

        The workspace declares the modules (``build`` + ``live`` by default):
        ``build.flat(live.fetch(...))``. A workspace with no value modules has
        an empty dict — captions that need a value then say so at format time.
        """
        names = [str(n) for n in self.modules.get("values") or []]
        if not names:
            return {}
        built = self.module(names[0])
        live = self.module(names[1]) if len(names) > 1 else None
        if live is not None:
            return built.flat(live.fetch(strict=True))
        return built.flat(built.fetch(strict=True))

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def rel(self, path: Path) -> str:
        """A path as the project sees it (relative when inside, else absolute)."""
        try:
            return str(Path(path).relative_to(self.path))
        except ValueError:
            return str(path)


def resolve_workspace(explicit: str | Path | None = None) -> BroadcastWorkspace:
    """--workspace → ``NAVIG_BROADCAST_WORKSPACE`` → the declared legacy folder."""
    if explicit:
        return BroadcastWorkspace.load(explicit)
    env = (os.environ.get("NAVIG_BROADCAST_WORKSPACE") or "").strip()
    if env:
        return BroadcastWorkspace.load(env)
    if LEGACY_WORKSPACE.is_dir():
        return BroadcastWorkspace.load(LEGACY_WORKSPACE)
    raise WorkspaceError(
        "no workspace: pass --workspace, set NAVIG_BROADCAST_WORKSPACE, or add a "
        '"broadcast" block to <workspace>/channel.json')
