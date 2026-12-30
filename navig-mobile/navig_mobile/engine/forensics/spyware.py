"""Spyware scanning via MVT (Amnesty Mobile Verification Toolkit).

MVT is **detected + invoked as a subprocess, never imported** (its license is
use-restricted). Current MVT CLI (verified against the source):

  * iOS      → ``mvt-ios check-backup BACKUP_PATH -o <out> [--iocs <stix2>]``
  * Android  → ``mvt-android check-bugreport BUGREPORT -o <out> [--iocs <stix2>]``
    (note: ``mvt-android check-adb`` was **removed** upstream — the live-device
    path is a bugreport/AndroidQF acquisition, then check-bugreport.)

Public indicators of compromise are necessary-but-not-sufficient: a clean MVT run
does not prove a device is uncompromised. We surface that honestly.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any
from navig_sdk.host import decode_console_result

from navig_sdk.host import command_name  # noqa: E402

# The command a user types here: `navig mobile` inside navig, `navig-mobile` on its own.
CMD = command_name("mobile")


class MvtUnavailable(RuntimeError):
    def __init__(self, platform: str):
        self.platform = platform
        super().__init__(
            f"MVT ({'mvt-ios' if platform == 'ios' else 'mvt-android'}) not found. "
            "Install it (pip install mvt) — note MVT's license is use-restricted; "
            f"review it before use. Then re-run. See `{CMD} doctor`."
        )


def find_mvt(platform: str) -> str | None:
    return shutil.which("mvt-ios" if platform == "ios" else "mvt-android")


def _run_mvt(argv: list[str], *, timeout: int = 1800) -> tuple[int, str, str]:
    """Run an MVT command. Isolated for test monkeypatching."""
    proc = decode_console_result(subprocess.run(argv, capture_output=True, timeout=timeout))
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def scan(platform: str, acquisition_path: str, out_dir: str, *,
         iocs: str | None = None) -> dict[str, Any]:
    """Run the platform's MVT check against an acquisition; results → ``out_dir``."""
    exe = find_mvt(platform)
    if not exe:
        raise MvtUnavailable(platform)
    cmd = "check-backup" if platform == "ios" else "check-bugreport"
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    argv = [exe, cmd, "--output", str(out_dir)]
    if iocs:
        argv += ["--iocs", iocs]
    argv.append(str(acquisition_path))
    # The output dir is reused across runs (`scan backup` defaults to ./mvt-results), so a
    # detection file an EARLIER flagged scan left behind must not flag this one: only the
    # files this run wrote or rewrote count.
    stale = _detection_files(Path(out_dir))
    rc, out, err = _run_mvt(argv)
    detections = _count_detections(Path(out_dir), skip=stale)
    return {
        "tool": f"{'mvt-ios' if platform == 'ios' else 'mvt-android'} {cmd}",
        "output": str(out_dir),
        "returncode": rc,
        "detections": detections,
        "clean": rc == 0 and detections == 0,
        "stderr_tail": (err.strip().splitlines() or [""])[-1],
        "caveat": "Public IOCs are necessary but not sufficient — a clean scan is "
                  "not proof a device is uncompromised.",
    }


def check_iocs(platform: str, results_dir: str, iocs: str) -> dict[str, Any]:
    """Re-check an existing MVT results folder against a STIX2 IOC feed."""
    exe = find_mvt(platform)
    if not exe:
        raise MvtUnavailable(platform)
    argv = [exe, "check-iocs", "--iocs", iocs, str(results_dir)]
    rc, out, err = _run_mvt(argv, timeout=600)
    return {"returncode": rc, "detections": _count_detections(Path(results_dir)),
            "stdout_tail": (out.strip().splitlines() or [""])[-1]}


def _detection_files(out_dir: Path) -> dict[Path, tuple[int, int]]:
    """Every ``*_detected.json`` under ``out_dir`` with its ``(mtime_ns, size)``."""
    found: dict[Path, tuple[int, int]] = {}
    if not out_dir.exists():
        return found
    for f in out_dir.rglob("*_detected.json"):
        try:
            st = f.stat()
        except OSError:
            continue
        found[f] = (st.st_mtime_ns, st.st_size)
    return found


def _count_detections(out_dir: Path,
                      skip: dict[Path, tuple[int, int]] | None = None) -> int:
    """MVT writes ``*_detected.json`` files when IOCs match — count their entries.

    ``skip`` holds files seen before a run (see :func:`_detection_files`); one still
    unchanged afterwards is a stale result from an earlier scan and is not counted.
    """
    total = 0
    skip = skip or {}
    for f, sig in _detection_files(out_dir).items():
        if skip.get(f) == sig:
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            total += len(data) if isinstance(data, list) else 1
        except Exception:
            total += 1  # a detection file exists even if unparsable
    return total
