"""PNG capture with a local Chromium — no browser automation package needed.

The trick that keeps this dependency-free: the report measures itself. In
``?shot=1`` mode ``debrief.js`` keeps writing ``<title>H:<scrollHeight></title>``,
so a first ``--dump-dom`` pass reads an exact page height; the second pass sets
``--window-size=W,H`` and Chromium's own ``--screenshot`` captures the whole
thing. Two headless launches, no CDP client, no Node, no Playwright.

Each section can be captured alone with ``?shot=1&only=<id>`` — that is what
makes per-section images (the ones worth pasting into a chat) cheap.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Sequence

from navig_debrief.facts import DebriefError

MAX_HEIGHT = 16000  # Chromium starts refusing very tall surfaces; segment instead.
MIN_HEIGHT = 420


def _creationflags() -> int:
    # Never flash a console window when a CLI or the daemon shells out on Windows.
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_creationflags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise DebriefError(f"headless browser timed out after {timeout:.0f}s") from exc
    except OSError as exc:
        raise DebriefError(f"could not start the browser: {exc}") from exc


_WINDOWS_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)
_POSIX_NAMES = ("microsoft-edge", "msedge", "chrome", "chromium", "google-chrome", "chromium-browser")


def find_browser() -> Path | None:
    """First installed Chromium-family browser, or ``None`` (shots are optional)."""
    for candidate in _WINDOWS_CANDIDATES:
        if Path(candidate).is_file():
            return Path(candidate)
    for name in _POSIX_NAMES:
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def _base_args(browser: Path, profile: str) -> list[str]:
    return [
        str(browser),
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--disable-extensions",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        f"--user-data-dir={profile}",
    ]


def _url(report: Path, query: str) -> str:
    return report.resolve().as_uri() + ("?" + query if query else "")


def measure_height(browser: Path, url: str, width: int = 1280, settle_ms: int = 9000) -> int:
    """Render once and read the height the page reports in its title."""
    with tempfile.TemporaryDirectory(prefix="debrief-measure-") as profile:
        cmd = _base_args(browser, profile) + [
            f"--window-size={width},600",
            f"--virtual-time-budget={settle_ms}",
            "--dump-dom",
            url,
        ]
        proc = _run(cmd, timeout=90)
    stdout = proc.stdout or ""
    match = re.search(r"H:(\d{3,6})", stdout)
    if not match:
        return 0
    return int(match.group(1))


def shoot(
    browser: Path,
    url: str,
    png: Path,
    width: int,
    height: int,
    settle_ms: int = 9000,
    dpr: int = 1,
) -> Path:
    """Screenshot one URL at exactly ``width × height`` CSS pixels."""
    png.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="debrief-shot-") as profile:
        args = _base_args(browser, profile) + [
            f"--window-size={width},{height}",
            f"--virtual-time-budget={settle_ms}",
            f"--force-device-scale-factor={max(1, dpr)}",
            f"--screenshot={png}",
            url,
        ]
        _run(args, timeout=120)
    for _ in range(80):
        if png.is_file() and png.stat().st_size > 0:
            return png
        time.sleep(0.1)
    raise DebriefError(f"headless browser produced no image for {url}")


def capture(
    report: Path,
    out_dir: Path,
    width: int = 1280,
    sections: Sequence[str] | None = None,
    dpr: int = 1,
    settle_ms: int = 9000,
) -> list[dict[str, Any]]:
    """Capture the full report plus (optionally) one PNG per section."""
    browser = find_browser()
    if browser is None:
        raise DebriefError(
            "no Edge/Chrome found — install Microsoft Edge or pass --no-shots to skip PNGs"
        )
    made: list[dict[str, Any]] = []

    full_url = _url(report, "shot=1")
    height = measure_height(browser, full_url, width, settle_ms) or 9000
    height = max(MIN_HEIGHT, min(MAX_HEIGHT, height))
    png = shoot(browser, full_url, out_dir / "report.png", width, height, settle_ms, dpr)
    made.append({"id": "report", "path": str(png), "width": width, "height": height})

    for sid in sections or []:
        url = _url(report, f"shot=1&only={sid}")
        section_height = measure_height(browser, url, width, settle_ms) or 1200
        section_height = max(MIN_HEIGHT, min(MAX_HEIGHT, section_height))
        out = shoot(browser, url, out_dir / f"{sid}.png", width, section_height, settle_ms, dpr)
        made.append({"id": sid, "path": str(out), "width": width, "height": section_height})
    return made


def capture_url(
    url: str,
    png: Path,
    width: int = 1280,
    height: int = 800,
    settle_ms: int = 9000,
    dpr: int = 1,
) -> Path:
    """Screenshot any page (a live app URL, a local file) at a fixed viewport.

    External pages cannot report their own height the way the report does (they
    do not run our ``?shot=1`` title trick), so this is a viewport capture —
    enough for a before/after of an interface, without pretending to be a
    full-page render.
    """
    browser = find_browser()
    if browser is None:
        raise DebriefError("no Edge/Chrome found — install Microsoft Edge to capture pages")
    return shoot(browser, url, png, width, height, settle_ms, dpr)


def print_pdf(
    page: Path,
    pdf: Path,
    width: int = 1280,
    height: int = 720,
    settle_ms: int = 9000,
) -> Path:
    """Print a local page to PDF with the same headless Chromium (no new deps).

    The deck's ``@media print`` rules lay every slide out as one landscape page,
    so the PDF keeps the presentation's hierarchy without any JS running.
    """
    browser = find_browser()
    if browser is None:
        raise DebriefError("no Edge/Chrome found — install Microsoft Edge to export PDFs")
    pdf.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="debrief-pdf-") as profile:
        cmd = _base_args(browser, profile) + [
            f"--print-to-pdf={pdf}",
            "--no-pdf-header-footer",
            f"--window-size={width},{height}",
            f"--virtual-time-budget={settle_ms}",
            page.resolve().as_uri(),
        ]
        _run(cmd, timeout=120)
    for _ in range(80):
        if pdf.is_file() and pdf.stat().st_size > 0:
            return pdf
        time.sleep(0.1)
    raise DebriefError(f"headless browser produced no PDF for {page}")
