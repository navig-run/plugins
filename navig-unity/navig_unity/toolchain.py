"""The Unity toolchain on this machine, read through Unity's own CLI (`unity`).

Unity Hub 4 no longer installs editors from the command line; the standalone Unity CLI does.
This module only reads state and builds commands. It never installs, signs in or activates a
licence by itself: those are the operator's decisions.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

ANDROID_MODULES = ("android", "android-sdk-ndk-tools", "android-open-jdk")
INSTALL_CLI_WINDOWS = "irm https://unity.com/install.ps1 | iex"
INSTALL_CLI_POSIX = "curl -fsSL https://unity.com/install.sh | bash"


class ToolchainError(Exception):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.hint = hint


def cli_path(env: dict[str, str] | None = None) -> str | None:
    """The Unity CLI executable, or None. NAVIG_UNITY_CLI overrides; a fresh install is found
    even before the terminal has picked up the new PATH entry."""
    env = env if env is not None else dict(os.environ)
    override = env.get("NAVIG_UNITY_CLI")
    if override:
        if override.lstrip().startswith("["):
            return override   # an argv prefix as a JSON list (tests substitute a fake CLI this way)
        return override if Path(override).is_file() else None
    found = shutil.which("unity", path=env.get("PATH"))
    if found:
        return found
    local = env.get("LOCALAPPDATA")
    candidates = [Path(local) / "Unity" / "bin" / "unity.exe"] if local else []
    candidates.append(Path.home() / ".unity" / "bin" / "unity")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def argv_prefix(exe: str) -> list[str]:
    return [str(part) for part in json.loads(exe)] if exe.lstrip().startswith("[") else [exe]


def install_cli_hint() -> str:
    command = INSTALL_CLI_WINDOWS if os.name == "nt" else INSTALL_CLI_POSIX
    return f"install Unity's CLI, then open a new terminal:  {command}"


def call(args: list[str], env: dict[str, str] | None = None, timeout: float = 60) -> dict[str, Any]:
    """Runs `unity <args> --format json` and returns the envelope. A failed command still returns
    its envelope (success false); only a missing CLI or unreadable output raises."""
    exe = cli_path(env)
    if exe is None:
        raise ToolchainError("the Unity CLI is not installed", install_cli_hint())
    try:
        proc = subprocess.run([*argv_prefix(exe), *args, "--format", "json", "--non-interactive", "--no-banner"],
                              capture_output=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL, check=False)
    except subprocess.TimeoutExpired:
        raise ToolchainError(f"`unity {' '.join(args)}` did not answer within {timeout:.0f} s") from None
    except OSError as exc:
        raise ToolchainError(f"could not run the Unity CLI: {exc}") from None
    text = proc.stdout.decode("utf-8", errors="replace")
    start = text.find("{")
    try:
        envelope = json.loads(text[start:]) if start >= 0 else None
    except ValueError:
        envelope = None
    if not isinstance(envelope, dict):
        raise ToolchainError(f"`unity {' '.join(args)}` printed no JSON (exit {proc.returncode})",
                             "update the CLI: unity self-update")
    return envelope


def _items(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    data = envelope.get("data")
    items = data.get("items") if isinstance(data, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def editors(env: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Editors installed on this machine: version, location, modules."""
    return _items(call(["editors", "--installed"], env))


def module_names(editor: dict[str, Any]) -> list[str]:
    """An installed editor's modules, as the Unity CLI names them: a `moduleNames` list of display
    names ("Android", "OpenJDK"), with `modules` holding the same as one comma-separated string."""
    names = editor.get("moduleNames")
    if isinstance(names, list):
        return [str(name) for name in names]
    joined = editor.get("modules")
    return [part.strip() for part in joined.split(",") if part.strip()] if isinstance(joined, str) else []


def has_android(editor: dict[str, Any]) -> bool:
    return any(name.lower() == "android" for name in module_names(editor))


def editor_executable(version: str, env: dict[str, str] | None = None) -> Path | None:
    """The Unity executable of an installed version, wherever the CLI put it."""
    try:
        installed = editors(env)
    except ToolchainError:
        return None
    for item in installed:
        if item.get("version") != version or not item.get("location"):
            continue
        location = Path(str(item["location"]))
        if location.is_file():
            return location
        for candidate in (location / "Editor" / "Unity.exe", location / "Unity.exe", location / "Editor" / "Unity",
                          location / "Unity.app" / "Contents" / "MacOS" / "Unity"):
            if candidate.is_file():
                return candidate
    return None


def account(env: dict[str, str] | None = None) -> dict[str, Any]:
    """{'signed_in': bool, 'email': str | None}"""
    data = call(["auth", "status"], env).get("data") or {}
    who = data.get("account") if isinstance(data.get("account"), dict) else {}
    return {"signed_in": bool(data.get("loggedIn")), "email": who.get("email") or who.get("name")}


def licenses(env: dict[str, str] | None = None) -> list[dict[str, Any]]:
    return _items(call(["license"], env))


def install_command(version: str, changeset: str | None, modules: tuple[str, ...] = ANDROID_MODULES) -> list[str]:
    """The exact Unity CLI arguments that install an editor with Android Build Support."""
    args = ["install", version]
    if changeset:
        args += ["--changeset", changeset]
    for module in modules:
        args += ["--module", module]
    return [*args, "--child-modules", "--yes", "--accept-eula"]
