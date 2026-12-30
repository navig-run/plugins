"""Send a companion line to the OBS stream overlay (navig-obs `show say`).

`navig obs show say` shows an alert card, speaks the line in the stage's voice and
plays the cached clip — i.e. exactly what "on stream" means for NAVIG. The
companion shells out to that command so both stay on the same voice/cache.
"""

from __future__ import annotations

import subprocess
import sys


def say(text: str, *, title: str | None = None, tone: str = "info", lang: str | None = None) -> tuple[bool, str]:
    """(ok, message). Never raises: a dead OBS is a warning on the card, not a crash."""
    if not text.strip():
        return False, "empty line"
    cmd = [sys.executable, "-m", "navig", "obs", "show", "say", text.strip(), "--tone", tone]
    if title:
        cmd += ["--title", title]
    if lang in ("en", "fr", "ru"):
        cmd += ["--lang", lang]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if out.returncode != 0:
        return False, (out.stderr or out.stdout).strip()[:400]
    return True, out.stdout.strip()
