"""The seam to ``navig-home``: a list-form subprocess, never an import.

Voice is a remote control for NAVIG, not a shell. Every action is a fixed argv
list assembled here; the user's words only ever become a single argv element and
only for a command this module names. ``subprocess`` runs the list form with
``shell=False``.

The control plane is ``navig home`` when it is installed. When it is not, the
call returns ``missing=True`` and the skills say exactly what to install instead
of pretending the house moved. Nothing here imports ``navig_home``: the seam is
the CLI, so the two plugins can land independently.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Sequence

try:  # NAVIG's canonical windowless-spawn helper; this plugin also runs standalone
    from navig.platform.process import spawn_kwargs
except ImportError:  # pragma: no cover - standalone without navig core
    def spawn_kwargs(**_kwargs: object) -> dict[str, object]:
        return {}

_log = logging.getLogger(__name__)

Runner = Callable[[list[str], float], "CommandResult"]


@dataclass
class CommandResult:
    """Outcome of one subprocess call."""

    ok: bool
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
    missing: bool = False
    timed_out: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "returncode": self.returncode,
            "missing": self.missing,
            "timed_out": self.timed_out,
        }


def _decode(data: bytes | str | None) -> str:
    if not data:
        return ""
    if isinstance(data, str):
        return data
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def run_cli(args: Sequence[str], timeout: float = 8.0) -> CommandResult:
    """Run a command as a list (no shell) and capture its text."""
    argv = list(args)
    try:
        from navig_sdk.host import run_text  # noqa: PLC0415 - lazy, optional standalone
    except ImportError:
        run_text = None
    if run_text is not None:
        try:
            process = run_text(argv, timeout=timeout)
        except FileNotFoundError:
            return CommandResult(ok=False, returncode=127, missing=True)
        except subprocess.TimeoutExpired:
            return CommandResult(ok=False, returncode=124, timed_out=True)
        return CommandResult(
            ok=process.returncode == 0,
            stdout=process.stdout or "",
            stderr=process.stderr or "",
            returncode=process.returncode,
        )
    try:
        process = subprocess.run(  # noqa: S603 - fixed argv list, no shell
            argv,
            capture_output=True,
            timeout=timeout,
            check=False,
            **spawn_kwargs(),
        )
    except FileNotFoundError:
        return CommandResult(ok=False, returncode=127, missing=True)
    except subprocess.TimeoutExpired:
        return CommandResult(ok=False, returncode=124, timed_out=True)
    return CommandResult(
        ok=process.returncode == 0,
        stdout=_decode(process.stdout),
        stderr=_decode(process.stderr),
        returncode=process.returncode,
    )


def one_line(text: str, limit: int = 240) -> str:
    """Collapse whitespace and trim — subprocess output never reaches speech raw."""
    return " ".join(str(text).split())[:limit].strip()


def json_payload(result: CommandResult) -> Any:
    """Parse a command's ``--json`` output, tolerating a banner line before it."""
    text = (result.stdout or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith(("{", "[")):
                try:
                    return json.loads(line)
                except ValueError:
                    continue
    return None


def devices_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Normalise ``navig home list --json`` (a list or ``{"devices": [...]}``)."""
    items: Any = payload
    if isinstance(payload, dict):
        for key in ("devices", "items", "home"):
            if isinstance(payload.get(key), list):
                items = payload[key]
                break
        else:
            items = []
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def failure_detail(result: CommandResult, command: str) -> str:
    """A short, honest reason for speech — never secrets, never a traceback."""
    if result.missing:
        return f"{command} is not installed."
    if result.timed_out:
        return f"{command} timed out."
    payload = json_payload(result)
    if isinstance(payload, dict):
        parts = [
            str(payload[key]).strip()
            for key in ("error", "detail", "hint", "message")
            if isinstance(payload.get(key), str) and str(payload[key]).strip()
        ]
        if parts:
            return one_line(" — ".join(parts))
    text = (result.stderr or "").strip() or (result.stdout or "").strip()
    if text:
        lines = [one_line(line).lstrip("✗⚠ℹ✓!* ") for line in text.splitlines() if line.strip()]
        if lines:
            return one_line(" — ".join(lines[-2:]))
    return f"{one_line(command)} exited with status {result.returncode}."


class HomeClient:
    """Dispatches safe actions through the ``navig home`` CLI."""

    def __init__(
        self,
        *,
        navig_bin: str = "navig",
        runner: Runner | None = None,
        timeout: float = 8.0,
        availability: Callable[[], bool] | None = None,
    ) -> None:
        self._runner: Runner = runner or run_cli
        self.timeout = timeout
        self._availability_probe = availability
        self.navig = shutil.which(navig_bin) or navig_bin
        self._available: bool | None = None

    # ── plumbing ─────────────────────────────────────────────────────────

    def available(self) -> bool:
        """Is ``navig home`` installed? Cached — a voice turn must stay fast."""
        if self._availability_probe is not None:
            return bool(self._availability_probe())
        if self._available is not None:
            return self._available
        result = self._runner([self.navig, "home", "--help"], min(5.0, self.timeout))
        self._available = result.ok and not result.missing
        return self._available

    def run(self, argv: Sequence[str], timeout: float | None = None) -> CommandResult:
        try:
            return self._runner(
                [self.navig, *argv], self.timeout if timeout is None else timeout
            )
        except FileNotFoundError:
            return CommandResult(ok=False, returncode=127, missing=True)
        except subprocess.TimeoutExpired:
            return CommandResult(ok=False, returncode=124, timed_out=True)

    def payload(self, result: CommandResult) -> Any:
        return json_payload(result)

    # ── actions ──────────────────────────────────────────────────────────

    def power(self, action: str, device: str) -> CommandResult:
        verb = action if action in ("on", "off", "toggle") else "on"
        return self.run(["home", verb, device, "--json"])

    def set_value(self, device: str, assignment: str) -> CommandResult:
        return self.run(["home", "set", device, assignment, "--json"])

    def vacuum(self, action: str, device: str) -> CommandResult:
        return self.run(["home", "vacuum", device, action, "--json"])

    def climate(self, device: str, action: str, value: str) -> CommandResult:
        return self.run(["home", "climate", device, action, str(value), "--json"])

    def scene(self, name: str) -> CommandResult:
        return self.run(["home", "scene", "run", name, "--json"])

    def status(self) -> CommandResult:
        return self.run(["home", "status", "--json"])

    def list_devices(self) -> CommandResult:
        return self.run(["home", "list", "--json"])

    def providers(self) -> CommandResult:
        return self.run(["home", "providers", "--json"])

    def speak(self, text: str, room: str = "") -> CommandResult:
        argv = ["home", "speak", text]
        if room:
            argv += ["--room", room]
        return self.run([*argv, "--json"], timeout=max(self.timeout, 30.0))

    # ── reads used by resolution / speech ────────────────────────────────

    def inventory(self) -> list[dict[str, Any]]:
        """The home inventory, or ``[]`` when navig-home is absent or fails."""
        if not self.available():
            return []
        result = self.list_devices()
        if not result.ok:
            return []
        return devices_from_payload(self.payload(result))

    def find_vacuum(self) -> str:
        """The id of the first vacuum in the inventory, or ``""``."""
        for entry in self.inventory():
            if str(entry.get("kind", "")).strip().lower() == "vacuum":
                return str(entry.get("id") or entry.get("name") or "")
        return ""
