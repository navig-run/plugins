"""Resolve a path the operator TYPED against the directory they typed it in.

``navig`` chdir's into the active space before a command runs, so ``Path("report.docx")`` lands
inside the space rather than where the operator stands. Core's ``navig.platform.paths`` fixes
that; this shim keeps working against an older core and standalone (where cwd is correct).
"""

from __future__ import annotations

import os
from pathlib import Path

try:
    from navig.platform.paths import resolve_user_path  # type: ignore[no-redef]
except ImportError:  # core older than the helper, or no navig at all

    def resolve_user_path(given: Path | str) -> Path:  # type: ignore[misc]
        path = Path(given).expanduser()
        if path.is_absolute():
            return path.resolve()
        origin = os.environ.get("NAVIG_INVOCATION_CWD")
        base = Path(origin) if origin and Path(origin).is_dir() else Path.cwd()
        return (base / path).resolve()


__all__ = ["resolve_user_path"]
