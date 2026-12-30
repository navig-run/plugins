"""The apps file: which dev servers and preview builds devhost can run on a systemd box.

`<navig config>/devhost/apps.json`, written by the user. Nothing about any project is
built in: names, ports, repositories and commands all come from that file.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from navig_devhost.engine import paths

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class AppsError(ValueError):
    """The apps file is missing, unreadable or wrong. The message says what to fix."""


@dataclass
class Preview:
    repo: Path
    port: int
    unit: str
    start: list[str]
    build: Optional[list[str]] = None  # None: served from source, no build step
    cwd: str = ""                      # sub-folder of a monorepo
    artifact: str = ".next"            # exists only once a build finished
    health: str = "/"
    env: dict[str, str] = field(default_factory=dict)
    environment_files: list[str] = field(default_factory=list)  # systemd EnvironmentFile=
    copy_env: list[str] = field(default_factory=lambda: [
        ".env", ".env.server", ".env.local", ".env.production", ".env.production.local"])
    memory_max: str = "3G"


@dataclass
class App:
    name: str
    port: int
    unit: str
    url: str
    preview: Optional[Preview] = None


@dataclass
class Apps:
    apps: dict[str, App]
    min_free_mb: int = 2500
    max_running: int = 1
    ttl_minutes: int = 90
    wait_seconds: int = 90
    previews_dir: Optional[Path] = None

    def get(self, name: str) -> App:
        if name not in self.apps:
            raise AppsError(f"unknown app '{name}' (configured: {', '.join(self.apps) or 'none'})")
        return self.apps[name]

    def previews(self) -> Path:
        return self.previews_dir or paths.devhost_dir() / "previews"


def apps_path() -> Path:
    return paths.devhost_dir() / "apps.json"


def _argv(value: object, where: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise AppsError(f"{where} must be a list of strings, e.g. [\"npm\", \"run\", \"build\"]")
    return list(value)


def _preview(name: str, raw: dict) -> Preview:
    for key in ("repo", "port", "start"):
        if key not in raw:
            raise AppsError(f"apps.{name}.preview needs '{key}'")
    known = Preview.__dataclass_fields__
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise AppsError(f"apps.{name}.preview has unknown keys: {', '.join(unknown)}")
    values = dict(raw)
    values["repo"] = Path(raw["repo"]).expanduser()
    values["port"] = int(raw["port"])
    values["unit"] = raw.get("unit") or f"{name}-preview"
    values["start"] = _argv(raw["start"], f"apps.{name}.preview.start")
    if raw.get("build") is not None:
        values["build"] = _argv(raw["build"], f"apps.{name}.preview.build")
    return Preview(**values)


def load() -> Apps:
    path = apps_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise AppsError(f"no apps file yet: create {path} (format: the plugin's README)") from None
    except (OSError, ValueError) as exc:
        raise AppsError(f"cannot read {path}: {exc}") from None
    apps: dict[str, App] = {}
    for name, item in (raw.get("apps") or {}).items():
        if not _NAME_RE.match(name):
            raise AppsError(f"app name '{name}': use letters, digits, '-' and '_'")
        if "port" not in item:
            raise AppsError(f"apps.{name} needs 'port'")
        apps[name] = App(
            name=name, port=int(item["port"]), unit=item.get("unit") or f"{name}-dev",
            url=item.get("url") or f"https://{name}.test",
            preview=_preview(name, item["preview"]) if item.get("preview") else None,
        )
    settings = {k: int(raw[k]) for k in ("min_free_mb", "max_running", "ttl_minutes", "wait_seconds") if k in raw}
    previews_dir = Path(raw["previews_dir"]).expanduser() if raw.get("previews_dir") else None
    return Apps(apps=apps, previews_dir=previews_dir, **settings)
