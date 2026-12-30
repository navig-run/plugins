"""Control and status for the caption engine: two JSON files, no daemon.

* ``captions.json`` (control) — what the operator wants: ``{"lang": "fr"|"ru",
  "enabled": bool, "model": str, "device": str|null}``. The CLI writes it; the
  running engine re-reads it every loop, so a language switch takes effect on
  the next phrase without restarting anything.
* ``captions-status.json`` (status) — what the engine is ACTUALLY doing,
  written by the engine: state, pid, heartbeat, model, device, latency
  numbers, last error. Status older than :data:`STALE_S` means the engine is
  gone, whatever the file says.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

LANGS = ("fr", "ru")
DEFAULT_MODEL = "large-v3"
STALE_S = 10.0  # a heartbeat older than this = no engine running
_WRITE_LOCK = threading.Lock()  # capture and translation threads both save status


def state_dir() -> Path:
    return Path.home() / ".navig" / "obs-show"


def control_path() -> Path:
    return state_dir() / "captions.json"


def status_path() -> Path:
    return state_dir() / "captions-status.json"


@dataclass
class Control:
    lang: str = "fr"
    enabled: bool = False
    model: str = DEFAULT_MODEL
    device: str | None = None

    @classmethod
    def load(cls, path: Path | None = None) -> Control:
        try:
            raw = json.loads((path or control_path()).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        c = cls()
        if raw.get("lang") in LANGS:
            c.lang = raw["lang"]
        c.enabled = bool(raw.get("enabled", False))
        c.model = str(raw.get("model") or DEFAULT_MODEL)
        c.device = str(raw["device"]) if raw.get("device") else None
        return c

    def save(self, path: Path | None = None) -> None:
        _write(path or control_path(), asdict(self))


@dataclass
class Status:
    state: str = "stopped"  # starting | listening | error | stopped
    pid: int = 0
    heartbeat: float = 0.0
    lang: str = ""
    model: str = ""
    compute: str = ""  # e.g. "cuda int8_float16"
    device: str = ""
    captions: int = 0
    last_caption: str = ""
    last_caption_at: float = 0.0
    latency_median_s: float = 0.0
    latency_p95_s: float = 0.0
    error: str = ""
    warnings: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path | None = None) -> Status:
        try:
            raw = json.loads((path or status_path()).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        known = {k: raw[k] for k in cls.__dataclass_fields__ if k in raw}
        return cls(**known)

    def save(self, path: Path | None = None) -> None:
        self.heartbeat = time.time()
        _write(path or status_path(), asdict(self))

    def alive(self, now: float | None = None) -> bool:
        if self.state == "stopped" or not self.pid:
            return False
        return ((now or time.time()) - self.heartbeat) < STALE_S

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["alive"] = self.alive()
        return d


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    with _WRITE_LOCK:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
