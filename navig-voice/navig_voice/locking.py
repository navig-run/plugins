"""One OS-level file lock: config writes, and one worker per microphone.

The operating system drops the lock when its process dies, so a crash never leaves a
speaker "busy" the way a pid file would.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any


class LockBusy(RuntimeError):
    """Another process holds the lock."""


class FileLock:
    """``with FileLock(path, timeout=5):`` — ``timeout=0`` tries exactly once."""

    def __init__(self, path: Path, *, timeout: float = 5.0) -> None:
        self.path = path
        self.timeout = timeout
        self._handle: Any = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")  # noqa: SIM115 - held until release()
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                _lock(handle)
            except OSError:
                if time.monotonic() >= deadline:
                    handle.close()
                    raise LockBusy(f"{self.path.name} is held by another process") from None
                time.sleep(0.02)
                continue
            self._handle = handle
            return

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                _unlock(handle)
            finally:
                handle.close()

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def is_held(path: Path) -> bool:
    """Is some process holding this lock right now?"""
    if not path.exists():
        return False
    lock = FileLock(path, timeout=0)
    try:
        lock.acquire()
    except LockBusy:
        return True
    lock.release()
    return False


if sys.platform == "win32":  # spelled this way, a type checker skips the other branch
    import msvcrt

    def _lock(handle: Any) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(handle: Any) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(handle: Any) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(handle: Any) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


__all__ = ["FileLock", "LockBusy", "is_held"]
