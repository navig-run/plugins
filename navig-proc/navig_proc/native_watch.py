"""Live file-change events on Windows, via ``ReadDirectoryChangesW`` (ctypes).

This is the bricolage that makes a Procmon-class file feed possible without a
kernel driver or ETW: the Win32 API reports create/modify/delete/rename events for
a directory tree from a plain user-mode handle. No admin, no install.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

_IS_WINDOWS = os.name == "nt"

FILE_LIST_DIRECTORY = 0x0001
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
FILE_SHARE_DELETE = 0x4
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000

FILE_NOTIFY_CHANGE_FILE_NAME = 0x01
FILE_NOTIFY_CHANGE_DIR_NAME = 0x02
FILE_NOTIFY_CHANGE_ATTRIBUTES = 0x04
FILE_NOTIFY_CHANGE_SIZE = 0x08
FILE_NOTIFY_CHANGE_LAST_WRITE = 0x10
FILE_NOTIFY_CHANGE_LAST_ACCESS = 0x20
FILE_NOTIFY_CHANGE_CREATION = 0x40
FILE_NOTIFY_CHANGE_SECURITY = 0x100

_WATCH_ALL = (
    FILE_NOTIFY_CHANGE_FILE_NAME
    | FILE_NOTIFY_CHANGE_DIR_NAME
    | FILE_NOTIFY_CHANGE_SIZE
    | FILE_NOTIFY_CHANGE_LAST_WRITE
    | FILE_NOTIFY_CHANGE_CREATION
)

_ACTION = {
    1: "created",
    2: "deleted",
    3: "modified",
    4: "renamed-from",
    5: "renamed-to",
}


@dataclass(frozen=True)
class FileEvent:
    ts: float
    action: str
    path: str
    is_dir: bool = False


if _IS_WINDOWS:  # pragma: no cover - Windows-only

    class _FILE_NOTIFY_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("NextEntryOffset", wintypes.DWORD),
            ("Action", wintypes.DWORD),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * 1),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.ReadDirectoryChangesW.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, ctypes.c_void_p,
    ]
    _kernel32.ReadDirectoryChangesW.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenThread.restype = wintypes.HANDLE
    _kernel32.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
    _kernel32.CancelSynchronousIo.restype = wintypes.BOOL

    _INVALID_HANDLE = wintypes.HANDLE(-1).value
    _THREAD_TERMINATE = 0x0001


class FileWatcher:
    """Watch one directory subtree and push :class:`FileEvent` objects to *on_event*.

    Windows-only; on other platforms the context manager is a no-op. The watcher
    runs one daemon thread. ``stop()`` closes the handle (which unblocks the read)
    and joins. Events never raise into the caller.
    """

    def __init__(
        self,
        root: Path | str,
        on_event: Callable[[FileEvent], None],
        *,
        recursive: bool = True,
        buffer_size: int = 64 * 1024,
    ) -> None:
        self.root = Path(root)
        self.on_event = on_event
        self.recursive = recursive
        self.buffer_size = buffer_size
        self._handle: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._running = False

    @property
    def supported(self) -> bool:
        return _IS_WINDOWS and os.path.isdir(self.root)

    def __enter__(self) -> "FileWatcher":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def start(self) -> bool:
        if not self.supported:
            return False
        handle = _kernel32.CreateFileW(
            str(self.root),
            FILE_LIST_DIRECTORY,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS,
            None,
        )
        if not handle or handle == _INVALID_HANDLE:
            return False
        self._handle = handle
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="navig-filewatch", daemon=True)
        self._thread.start()
        return True

    def _loop(self) -> None:  # pragma: no cover - Windows-only
        buffer = ctypes.create_string_buffer(self.buffer_size)
        returned = wintypes.DWORD(0)
        while self._running:
            ok = _kernel32.ReadDirectoryChangesW(
                self._handle,
                buffer,
                self.buffer_size,
                self.recursive,
                _WATCH_ALL,
                ctypes.byref(returned),
                None,
                None,
            )
            if not ok or not self._running:
                break
            offset = 0
            while True:
                info = ctypes.cast(
                    ctypes.byref(buffer, offset), ctypes.POINTER(_FILE_NOTIFY_INFORMATION)
                ).contents
                if info.FileNameLength:
                    name = ctypes.wstring_at(
                        ctypes.addressof(info) + _FILE_NOTIFY_INFORMATION.FileName.offset,
                        info.FileNameLength // ctypes.sizeof(ctypes.c_wchar),
                    )
                    action = _ACTION.get(info.Action, "changed")
                    target = str(self.root / name)
                    try:
                        self.on_event(
                            FileEvent(time.time(), action, target, is_dir=False)
                        )
                    except Exception:
                        pass
                if info.NextEntryOffset == 0:
                    break
                offset += info.NextEntryOffset

    def stop(self) -> None:
        self._running = False
        # Closing a directory handle does NOT unblock a synchronous ReadDirectoryChangesW
        # issued by another thread (it deadlocks the closer). Cancel that thread's pending
        # synchronous I/O first — CancelSynchronousIo is the documented tool for exactly this.
        if self._thread and self._thread.ident:
            thread_handle = _kernel32.OpenThread(_THREAD_TERMINATE, False, self._thread.ident)
            if thread_handle:
                _kernel32.CancelSynchronousIo(thread_handle)
                _kernel32.CloseHandle(thread_handle)
        if self._handle:
            try:
                _kernel32.CloseHandle(self._handle)
            except OSError:
                pass
            self._handle = None
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None
