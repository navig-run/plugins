"""Open a generated document in Typora — or the operator's own editor — so long text is readable.

A delegation that produces an article or a report is not useful in a terminal: the operator wants to
read and annotate it. Typora is the natural target on this machine (Markdown-first), and it is a
plain desktop app, so opening it is a detached spawn — no CDP needed or possible (Typora's Chromium
has remote debugging disabled).

Editor resolution order: ``--editor`` (a name, ``default``, or a path) → ``NAVIG_PERPLEXITY_EDITOR`` →
Typora at its usual install locations → the OS default handler for ``.md``.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any

#: Typora's per-user and per-machine install locations, Windows first.
_WINDOWS_TYPORA = (
    r"%LOCALAPPDATA%\Programs\Typora\Typora.exe",
    r"%PROGRAMFILES%\Typora\Typora.exe",
    r"%PROGRAMFILES(X86)%\Typora\Typora.exe",
)
_MAC_TYPORA = "/Applications/Typora.app"


class EditorError(RuntimeError):
    """The document could not be handed to an editor."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


def typora_path() -> Path | None:
    """The Typora executable when it is installed (or pointed at by an env var)."""
    override = os.environ.get("NAVIG_PERPLEXITY_TYPORA", "").strip()
    if override:
        path = Path(os.path.expandvars(override))
        return path if path.exists() else None
    if platform.system() == "Windows":
        for candidate in _WINDOWS_TYPORA:
            path = Path(os.path.expandvars(candidate))
            if path.exists():
                return path
        found = shutil.which("typora")
        return Path(found) if found else None
    if platform.system() == "Darwin":
        path = Path(_MAC_TYPORA)
        return path if path.exists() else None
    found = shutil.which("typora")
    return Path(found) if found else None


def resolve_editor(choice: str = "") -> tuple[str, Path | None]:
    """Decide what opens the document: ``("typora", exe)``, ``("default", None)`` or ``("path", exe)``."""
    wanted = (choice or os.environ.get("NAVIG_PERPLEXITY_EDITOR", "") or "").strip()
    if wanted:
        lowered = wanted.lower()
        if lowered in ("typora", "md", "markdown"):
            path = typora_path()
            if path is None:
                raise EditorError(
                    "Typora is not installed where I look",
                    "install Typora, or set NAVIG_PERPLEXITY_TYPORA / pass --editor <path>",
                )
            return "typora", path
        if lowered in ("default", "system", "os"):
            return "default", None
        path = Path(os.path.expandvars(wanted))
        if not path.exists():
            raise EditorError(f"editor not found: {path}", "pass --editor default, or a real path")
        return "path", path
    path = typora_path()
    if path is not None:
        return "typora", path
    return "default", None


def _spawn_detached(args: list[str]) -> None:
    creationflags = 0
    if platform.system() == "Windows":
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    subprocess.Popen(  # noqa: S603 - a resolved editor path and one existing file
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )


def open_document(path: str, *, editor: str = "") -> dict[str, Any]:
    """Open *path* in Typora (or the configured editor); the call returns, the app stays open."""
    target = Path(str(path)).expanduser()
    if not target.exists():
        raise EditorError(f"document not found: {target}", "write it first (write --out <file>)")
    kind, exe = resolve_editor(editor)
    system = platform.system()
    try:
        if kind == "typora":
            assert exe is not None
            if system == "Darwin":
                _spawn_detached(["open", "-a", str(exe), str(target)])
            else:
                _spawn_detached([str(exe), str(target)])
            return {"ok": True, "editor": "typora", "exe": str(exe), "path": str(target)}
        if kind == "path":
            assert exe is not None
            _spawn_detached([str(exe), str(target)])
            return {"ok": True, "editor": str(exe), "exe": str(exe), "path": str(target)}
        if system == "Windows":
            os.startfile(str(target))  # noqa: S606 - the operator's own default handler
        elif system == "Darwin":
            _spawn_detached(["open", str(target)])
        else:
            _spawn_detached(["xdg-open", str(target)])
        return {"ok": True, "editor": "default", "exe": "", "path": str(target)}
    except OSError as exc:
        raise EditorError(f"could not open {target} with {kind}: {exc}") from exc


def describe(state: dict[str, Any]) -> str:
    """One line for the CLI, naming what happened."""
    if not state.get("ok"):
        return "the document was not opened"
    editor = state.get("editor") or "editor"
    if state.get("exe"):
        editor = f"{editor} ({state['exe']})"
    return f"opened {state.get('path')} in {editor}"
