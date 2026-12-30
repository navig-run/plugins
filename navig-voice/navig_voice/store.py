"""Crash-safe JSON state for timers and alarms.

Two rules, both learned the hard way elsewhere in NAVIG:

* **A read never destroys data.** A state file that exists but is not valid JSON
  raises :class:`StateError` with the path and a fix, instead of being treated as
  empty and overwritten on the next write.
* **A write is atomic.** The content goes to a temp file in the same directory and
  is then replaced, so a crash between truncate and flush cannot empty the file.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

STATE_VERSION = 1
#: How long a reader waits for a file that is just being replaced.
READ_PATIENCE = 1.0


class StateError(RuntimeError):
    """A state file exists but could not be read. Never silently ignored."""


def read_json(path: Path) -> dict[str, Any]:
    """Read a JSON object; a missing or empty file reads as ``{}``."""
    deadline = time.monotonic() + READ_PATIENCE
    while True:
        try:
            raw = path.read_text(encoding="utf-8")
            break
        except FileNotFoundError:
            return {}
        except PermissionError as exc:
            # Windows refuses to open a file in the instant another process replaces it.
            if time.monotonic() >= deadline:
                raise StateError(f"could not read {path}: {exc}") from exc
            time.sleep(0.01)
        except OSError as exc:
            raise StateError(f"could not read {path}: {exc}") from exc
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise StateError(
            f"{path} is not valid JSON ({exc}) — fix it, or delete it to start clean"
        ) from exc
    if not isinstance(data, dict):
        raise StateError(f"{path} must contain a JSON object — delete it to start clean")
    return data


def write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write *payload* atomically (temp file + replace), creating the directory."""
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        from navig_sdk.host import atomic_write_text  # noqa: PLC0415 - optional at import
    except ImportError:
        _atomic_write(path, text)
        return
    atomic_write_text(path, text)


def _atomic_write(path: Path, text: str) -> None:
    """The last-resort atomic write, for a standalone run without navig-sdk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
