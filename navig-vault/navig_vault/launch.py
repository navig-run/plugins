"""Launching a child with resolved secrets, and the private files some programs need.

``run_child`` is the one launcher behind ``vault run`` and ``vault inject -- …``:

* the child runs in the directory the operator invoked NAVIG from (``cwd``);
* ``argv[0]`` is looked up on the CHILD's PATH with ``shutil.which`` — on Windows
  that applies PATHEXT, so ``npm`` finds ``npm.cmd`` (a bare CreateProcess does not);
* secrets travel only in the environment, never argv;
* POSIX: SIGTERM/SIGHUP sent to NAVIG are forwarded to the child; SIGINT is left to
  the terminal, which already delivers it to the whole foreground group;
  Windows: Ctrl+C reaches the child directly, NAVIG keeps waiting for it;
* the exit status is the child's (a POSIX death by signal N → 128+N).

``private_dir`` is where a secret that must be a FILE lives: a fresh ``mkdtemp``
directory (0700; on Windows inside the per-user temp dir, which only this user,
SYSTEM and administrators can open), files created 0600 before any byte is
written, removed on exit. A crash cannot run the cleanup, so every new directory
first sweeps old ones whose owning process is gone. A file is still a file: any
process running as this user (or an administrator) can read it while it exists.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

__all__ = ["CommandNotFound", "private_dir", "run_child", "sweep_stale_dirs", "write_private"]

_PREFIXES = ("navig-run-", "navig-inject-")
_OWNER = ".owner"


class CommandNotFound(FileNotFoundError):
    pass


def _which(argv0: str, env: dict[str, str], cwd: str | None = None) -> str:
    if os.path.dirname(argv0):
        # Relative to the directory the child runs in (Windows would otherwise
        # resolve it against NAVIG's own cwd).
        return os.path.join(cwd, argv0) if cwd and not os.path.isabs(argv0) else argv0
    path = env.get("PATH")
    if path is None and os.name == "nt":
        path = next((v for k, v in env.items() if k.upper() == "PATH"), None)
    found = shutil.which(argv0, path=path)
    if found is None:
        raise CommandNotFound(argv0)
    return found


def run_child(argv: list[str], env: dict[str, str], cwd: str | os.PathLike | None = None) -> int:
    """Run *argv* with *env* in *cwd*; return its exit status. ``CommandNotFound`` if absent.

    Callers inside the NAVIG CLI pass ``navig.platform.paths.invocation_cwd()``:
    ``main.py`` has already chdir'd into the active space, and a child started in
    the process cwd would run ``npm run dev`` in the wrong project.
    """
    where = os.fspath(cwd) if cwd is not None else None
    command = [_which(argv[0], env, where), *argv[1:]]
    try:
        proc = subprocess.Popen(command, env=env, cwd=where)  # noqa: S603 — the operator's own command
    except FileNotFoundError:
        raise CommandNotFound(argv[0]) from None
    previous: dict[int, object] = {}
    if os.name != "nt":
        def forward(signum, _frame):
            with contextlib.suppress(ProcessLookupError):
                proc.send_signal(signum)

        # getattr: SIGHUP does not exist on Windows (this branch is POSIX-only anyway).
        for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", signal.SIGTERM)):
            with contextlib.suppress(ValueError, OSError):  # not the main thread: no handlers
                previous[sig] = signal.signal(sig, forward)
        with contextlib.suppress(ValueError, OSError):
            previous[signal.SIGINT] = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        while True:
            try:
                code = proc.wait()
                break
            except KeyboardInterrupt:  # Windows: the child got the Ctrl+C too; wait for it
                continue
    finally:
        for sig, handler in previous.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, handler)
    if code < 0:
        return 128 - code
    return code


# ── private files ────────────────────────────────────────────────────────────


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes  # noqa: PLC0415

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists, owned by someone else
        handle = ctypes.c_void_p(handle)
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sweep_stale_dirs(root: str | None = None) -> int:
    """Delete private dirs left by a NAVIG process that died before its cleanup ran."""
    base = Path(root or tempfile.gettempdir())
    removed = 0
    try:
        entries = list(base.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith(_PREFIXES) or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            pid = int((entry / _OWNER).read_text(encoding="ascii").strip() or 0)
        except (OSError, ValueError):
            continue  # not ours to judge (no marker): leave it
        if not _pid_alive(pid):
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed


def write_private(path: Path, content: str) -> None:
    """Create *path* exclusively, owner-only BEFORE the content is written."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if os.name == "nt":
            from ._compat import set_owner_only_file_permissions  # noqa: PLC0415

            set_owner_only_file_permissions(path)
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)


@contextlib.contextmanager
def private_dir(prefix: str = "navig-run-") -> Iterator[Path]:
    """A fresh owner-only directory, removed on exit (stale ones from crashes swept first)."""
    sweep_stale_dirs()
    path = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        (path / _OWNER).write_text(str(os.getpid()), encoding="ascii")
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
