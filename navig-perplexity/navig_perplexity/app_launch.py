"""Restarting an MSIX build: remember the exe, reuse a real launcher, say what Windows forbids.

The Store (MSIX) build installs under WindowsApps, a folder that cannot be listed, and opens without
a debug port when it is started from the Start menu. Started by its executable it does open one
(measured on 2026.12.31403). Three things are handled here:

* **Find the exe.** :func:`store_exe` reads its path from Windows' package list, app open or not.
* **Remember the exe.** While the app is running, its process knows its own path (the WindowsApps
  folder cannot be enumerated). That path is cached so `attach` after a quit does not have to guess.
* **Reuse the operator's launcher.** A shortcut or script that already carries the debug port is the
  way in when Windows refuses the direct start, so it is discovered and used.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
from pathlib import Path
from typing import Any

#: Store/MSIX installs live here; Windows blocks spawning them directly.
_STORE_MARKERS = ("\\windowsapps\\", "/windowsapps/")

#: The message an operator gets when Windows refuses the spawn — the fix, not the symptom.
STORE_HINT = (
    "The app could not be started with a debug port. Check, in order: (1) Perplexity is fully quit "
    "(tray icon too) — it is single-instance and focuses an existing window instead of opening a "
    "port; (2) the environment does not export ELECTRON_RUN_AS_NODE=1 — NAVIG strips it for the "
    "spawn, but a stray launcher may not; (3) the Store install is healthy "
    "(`Get-AppxPackage -Name PerplexityAI.PerplexityApp`). Else point NAVIG_PERPLEXITY_LAUNCHER at "
    "a launcher that starts the app with --remote-debugging-port=<port>."
)


def is_store_build(exe: str | Path | None) -> bool:
    """Is this executable inside a WindowsApps package (an MSIX install)?"""
    text = str(exe or "").replace("\\", "/").lower()
    return "windowsapps" in text


#: Where Windows lists the packages registered for this user (no PowerShell, no enumeration
#: of WindowsApps, which its ACL forbids).
_PACKAGES_KEY = (
    r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel"
    r"\Repository\Packages"
)
_PACKAGE_PREFIX = "PerplexityAI.PerplexityApp_"


def store_exe() -> Path | None:
    """The Store build's executable, from Windows' own package list. None when not installed.

    The path carries the version, so it is read fresh every time: a cached one is stale after
    each Store update.
    """
    if platform.system() != "Windows":
        return None
    import winreg  # noqa: PLC0415 - Windows only

    found: list[tuple[tuple[int, ...], Path]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PACKAGES_KEY) as packages:
            for index in range(winreg.QueryInfoKey(packages)[0]):
                name = winreg.EnumKey(packages, index)
                if not name.startswith(_PACKAGE_PREFIX):
                    continue
                with winreg.OpenKey(packages, name) as package:
                    root = str(winreg.QueryValueEx(package, "PackageRootFolder")[0])
                exe = Path(root) / "app" / "Perplexity.exe"
                if exe.exists():
                    version = name[len(_PACKAGE_PREFIX):].split("_")[0]
                    found.append((tuple(int(p) for p in version.split(".") if p.isdigit()), exe))
    except OSError:
        pass
    return max(found)[1] if found else None


def cache_path() -> Path:
    """Where the exe path is remembered: one small JSON file beside the plugin's data."""
    data_dir = os.environ.get("NAVIG_DATA_DIR") or os.environ.get("NAVIG_HOME") or ""
    if data_dir:
        base = Path(data_dir)
    else:
        base = Path.home() / ".navig" / "data"
    return base / "perplexity" / "app-exe.json"


def remember_exe(exe: str | Path) -> None:
    """Cache the executable we saw on a running process (best effort, never raises)."""
    path = Path(str(exe))
    if not str(path).strip():
        return
    try:
        target = cache_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"exe": str(path)}), encoding="utf-8")
    except OSError:
        return


def cached_exe() -> Path | None:
    """The remembered executable, when it still exists on disk."""
    try:
        data = json.loads(cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    raw = str(data.get("exe") or "").strip() if isinstance(data, dict) else ""
    if not raw:
        return None
    path = Path(raw)
    return path if path.exists() else None


def launcher_candidates() -> list[Path]:
    """Shortcuts and scripts that might start the app with a debug port.

    ``NAVIG_PERPLEXITY_LAUNCHER`` is used verbatim; otherwise the usual user locations are
    scanned for a Perplexity entry. Only paths that exist and look launchable are returned.
    """
    explicit = os.environ.get("NAVIG_PERPLEXITY_LAUNCHER", "").strip()
    if explicit:
        path = Path(explicit)
        return [path] if path.exists() else []

    if platform.system() != "Windows":
        return []
    roots = [
        Path.home() / "Desktop",
        Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path("C:/ProgramData/Microsoft/Windows/Start Menu/Programs"),
    ]
    extra = os.environ.get("NAVIG_PERPLEXITY_LAUNCHER_DIRS", "").strip()
    if extra:
        roots.extend(Path(part) for part in extra.split(os.pathsep) if part.strip())

    found: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        try:
            entries = list(root.rglob("*"))
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file():
                continue
            if entry.suffix.lower() not in {".lnk", ".cmd", ".bat", ".ps1", ".exe"}:
                continue
            if "perplex" not in entry.name.lower():
                continue
            found.append(entry)
    return found


def launch_via(launcher: Path, port: int) -> dict[str, Any]:
    """Run a launcher (or a script that starts the app) so the debug port can open."""
    try:
        if launcher.suffix.lower() == ".lnk" and platform.system() == "Windows":
            os.startfile(str(launcher))  # noqa: S606 - the operator's own shortcut
        elif launcher.suffix.lower() in {".cmd", ".bat"}:
            subprocess.Popen(["cmd", "/c", str(launcher), str(port)],  # noqa: S603,S607
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True)
        elif launcher.suffix.lower() == ".ps1":
            subprocess.Popen(  # noqa: S603,S607
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                 str(launcher), str(port)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True)
        else:
            subprocess.Popen([str(launcher), f"--remote-debugging-port={port}"],  # noqa: S603
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True)
    except OSError as exc:
        return {"ok": False, "error": f"could not start {launcher}: {exc}"}
    return {"ok": True, "launched": True, "launcher": str(launcher)}


def store_launch_error(port: int) -> dict[str, Any]:
    """The refusal an MSIX build deserves: what Windows blocks, and the two ways out."""
    return {
        "ok": False,
        "error": "Windows blocks launching this Store (MSIX) build with a debug port",
        "hint": STORE_HINT.replace("<port>", str(port)),
        "store_build": True,
        "next": [
            f'"<exe>" --remote-debugging-port={port}',
            "NAVIG_PERPLEXITY_LAUNCHER=<shortcut-or-script> navig perplexity attach",
        ],
    }
