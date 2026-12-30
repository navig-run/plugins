"""Locate an installed NAVIG Glass and read its discovery contract.

Discovery is deliberately boring: an explicit override, then ``PATH`` (which
covers winget links and MSIX app-execution aliases), then the per-user install
directory. Verification is one spawn of ``--navig-info`` against the candidate:
an executable that cannot answer the contract is reported as such — never
guessed about, never treated as healthy.

The contract itself lives in ``apps/glass/src/main.rs`` (``navig_info_json``).
It is a single line of JSON written to a temp file — a ``windows_subsystem``
binary cannot print to a console, and a temp file needs no socket, no daemon
and no secret, so Glass stays exactly as standalone as it was.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

#: Bumped only on a breaking shape change. Readers accept >= 1 and validate
#: required keys, so a newer Glass with extra keys still installs cleanly.
CONTRACT_PROTOCOL = 1

_ENV_OVERRIDE = "NAVIG_GLASS_EXE"
_EXE_NAMES = ("navig-glass.exe", "navig-glass")

#: macOS ships a bundle, where the executable is three directories deep. Linux installs
#: are plain files next to the other user binaries. Both were missing from discovery,
#: which is why `navig glass` reported "not installed" on a working macOS/Linux install.
_MACOS_BUNDLES = ("/Applications/NAVIG Glass.app", "~/Applications/NAVIG Glass.app")
_POSIX_INSTALL_DIRS = (
    "/opt/navig-glass",
    "/usr/local/lib/navig-glass",
    "~/.local/opt/navig-glass",
)


def _bundle_executable(bundle: str) -> Path:
    """Where a macOS ``.app`` keeps the executable the bundle is named after."""
    path = Path(bundle).expanduser()
    return path / "Contents" / "MacOS" / path.stem


@dataclass(frozen=True)
class Contract:
    protocol: int
    name: str
    version: str
    kinds: tuple[str, ...]


@dataclass(frozen=True)
class Install:
    """What discovery knows: always the executable, maybe its contract."""

    exe: Path
    contract: Contract | None = None
    note: str | None = None  # why the contract could not be read, when it could not


def candidates() -> list[Path]:
    """Ordered search list — override, PATH, known per-user install dirs."""
    out: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = str(path).lower()
        if key not in seen:
            seen.add(key)
            out.append(path)

    env = os.environ.get(_ENV_OVERRIDE, "").strip()
    if env:
        add(Path(env))
    for name in _EXE_NAMES:
        found = shutil.which(name)
        if found:
            add(Path(found))
    if sys.platform == "darwin":
        for bundle in _MACOS_BUNDLES:
            add(_bundle_executable(bundle))
        for name in _EXE_NAMES:
            add(Path("/usr/local/bin") / name)
            add(Path.home() / ".local" / "bin" / name)
    elif sys.platform != "win32":
        for directory in _POSIX_INSTALL_DIRS:
            add(Path(directory).expanduser() / "navig-glass")
        for name in _EXE_NAMES:
            add(Path.home() / ".local" / "bin" / name)

    local = os.environ.get("LOCALAPPDATA")
    if local:
        # per-user installer target (public install.ps1)
        add(Path(local) / "Programs" / "NAVIG Glass" / "navig-glass.exe")
        # winget links / MSIX app-execution aliases (existence checked by callers)
        links = Path(local) / "Microsoft" / "WindowsApps"
        for name in _EXE_NAMES:
            add(links / name)
    return out


def _default_contract_run(args: list[str]) -> None:
    """Spawn the candidate for ``--navig-info`` and wait for it to exit."""
    subprocess.run(args, timeout=4, check=False, capture_output=True)


# The single test seam: tests replace this, production never does.
contract_run = _default_contract_run


def read_contract(exe: Path) -> Contract | None:
    """Spawn ``exe --navig-info <tmp>`` and parse the JSON. None = no contract."""
    fd, raw_path = tempfile.mkstemp(prefix="navig-glass-info-", suffix=".json")
    os.close(fd)
    out = Path(raw_path)
    try:
        contract_run([str(exe), "--navig-info", str(out)])
        if not out.is_file():
            return None
        data = json.loads(out.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        protocol = data.get("protocol")
        version = data.get("version")
        kinds = data.get("kinds")
        if not isinstance(protocol, int) or protocol < CONTRACT_PROTOCOL:
            return None
        if not isinstance(version, str) or not version:
            return None
        if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
            return None
        return Contract(
            protocol=protocol,
            name=str(data.get("name") or "NAVIG Glass"),
            version=version,
            kinds=tuple(kinds),
        )
    except Exception:  # noqa: BLE001 — a broken probe is "no contract", not a crash
        return None
    finally:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass


def find_install(*, probe: bool = True) -> Install | None:
    """First existing candidate. ``probe=False`` skips the contract (launch-only)."""
    for exe in candidates():
        if not exe.is_file():
            continue
        if not probe:
            return Install(exe=exe)
        contract = read_contract(exe)
        if contract is not None:
            return Install(exe=exe, contract=contract)
        return Install(
            exe=exe,
            contract=None,
            note="executable found but the --navig-info contract was unreadable "
            "(an older Glass build, or the file is not NAVIG Glass)",
        )
    return None


def spawn_viewer(exe: Path, target: Path) -> None:
    """Start Glass on ``target`` — detached, because the viewer outlives us.

    A second Glass instance is a no-op handoff: the running host takes the path
    over its single-instance mutex (``Local\\NavigViewerHost``), so NAVIG never
    needs to know whether the viewer is already open.
    """
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        )
    else:
        # POSIX has no creation flags; a new session is what keeps the viewer alive when
        # the shell (or the gateway) that started it exits.
        kwargs["start_new_session"] = True
    subprocess.Popen([str(exe), str(target)], **kwargs)
