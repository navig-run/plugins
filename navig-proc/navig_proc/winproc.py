"""Fast process enumeration via the Windows toolhelp + process APIs (ctypes).

``psutil.process_iter`` resolves attributes per process and is routinely 20–50 s
for ~500 processes on a busy Windows box. The toolhelp snapshot gives pid/ppid/
name/thread count in one call, and a single ``OpenProcess`` per pid yields CPU time,
working set and image path — the whole table in well under a second. psutil remains
the fallback on other platforms and for single-process deep dives.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
from dataclasses import dataclass
from typing import Optional

_IS_WINDOWS = os.name == "nt"

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
MAX_PATH = 260


@dataclass(frozen=True)
class NativeProc:
    pid: int
    ppid: int
    name: str
    threads: int
    cpu_time: float   # seconds of kernel+user time
    rss: int
    exe: str
    private: int = 0    # committed bytes
    handles: int = 0
    created: float = 0.0  # unix time


if _IS_WINDOWS:  # pragma: no cover - Windows-only

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * MAX_PATH),
        ]

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetProcessHandleCount.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wintypes.DWORD,
    ]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    class _PERFORMANCE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("CommitTotal", ctypes.c_size_t),
            ("CommitLimit", ctypes.c_size_t),
            ("CommitPeak", ctypes.c_size_t),
            ("PhysicalTotal", ctypes.c_size_t),
            ("PhysicalAvailable", ctypes.c_size_t),
            ("SystemCache", ctypes.c_size_t),
            ("KernelTotal", ctypes.c_size_t),
            ("KernelPaged", ctypes.c_size_t),
            ("KernelNonpaged", ctypes.c_size_t),
            ("PageSize", ctypes.c_size_t),
            ("HandleCount", wintypes.DWORD),
            ("ProcessCount", wintypes.DWORD),
            ("ThreadCount", wintypes.DWORD),
        ]

    _psapi.GetPerformanceInfo.argtypes = [ctypes.POINTER(_PERFORMANCE_INFORMATION), wintypes.DWORD]
    _psapi.GetPerformanceInfo.restype = wintypes.BOOL

    def performance() -> dict[str, int]:
        """System-wide memory, kernel pools and object counts, in bytes. Empty when refused."""
        info = _PERFORMANCE_INFORMATION()
        info.cb = ctypes.sizeof(info)
        if not _psapi.GetPerformanceInfo(ctypes.byref(info), info.cb):
            return {}
        page = int(info.PageSize)
        return {
            "commit": info.CommitTotal * page, "commit_limit": info.CommitLimit * page,
            "cache": info.SystemCache * page, "pool_paged": info.KernelPaged * page,
            "pool_nonpaged": info.KernelNonpaged * page, "handles": int(info.HandleCount),
            "processes": int(info.ProcessCount), "threads": int(info.ThreadCount),
        }

    def _u64(high: int, low: int) -> int:
        return (int(high) << 32) | int(low)

    def _open(pid: int) -> Optional[int]:
        handle = _kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid
        )
        if not handle:
            handle = _kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        return handle or None

    def _details(pid: int) -> tuple[float, int, str, int, int, float]:
        handle = _open(pid)
        if not handle:
            return 0.0, 0, "", 0, 0, 0.0
        try:
            created, exited = _FILETIME(), _FILETIME()
            kernel, user = _FILETIME(), _FILETIME()
            cpu = started = 0.0
            if _kernel32.GetProcessTimes(
                handle, ctypes.byref(created), ctypes.byref(exited),
                ctypes.byref(kernel), ctypes.byref(user),
            ):
                total = _u64(kernel.dwHighDateTime, kernel.dwLowDateTime) + _u64(
                    user.dwHighDateTime, user.dwLowDateTime
                )
                cpu = total / 10_000_000.0
                # FILETIME counts from 1601, unix time from 1970.
                born = _u64(created.dwHighDateTime, created.dwLowDateTime) / 10_000_000.0
                started = max(0.0, born - 11_644_473_600)
            rss = private = 0
            counters = _PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
            if _psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                rss = int(counters.WorkingSetSize)
                private = int(counters.PagefileUsage)
            held = wintypes.DWORD(0)
            _kernel32.GetProcessHandleCount(handle, ctypes.byref(held))
            exe = ""
            buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buf))
            if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                exe = buf.value
            return cpu, rss, exe, private, int(held.value), started
        finally:
            _kernel32.CloseHandle(handle)

    def snapshot() -> dict[int, NativeProc]:
        """One toolhelp pass plus one process query per pid."""
        out: dict[int, NativeProc] = {}
        handle = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not handle or handle == INVALID_HANDLE_VALUE:
            return out
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        try:
            present = _kernel32.Process32FirstW(handle, ctypes.byref(entry))
            while present:
                pid = int(entry.th32ProcessID)
                if pid:
                    cpu, rss, exe, private, handles, created = _details(pid)
                    out[pid] = NativeProc(
                        pid=pid,
                        ppid=int(entry.th32ParentProcessID),
                        name=entry.szExeFile or "?",
                        threads=int(entry.cntThreads),
                        cpu_time=cpu,
                        rss=rss,
                        exe=exe,
                        private=private,
                        handles=handles,
                        created=created,
                    )
                present = _kernel32.Process32NextW(handle, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(handle)
        return out

else:  # pragma: no cover - non-Windows

    def snapshot() -> dict[int, NativeProc]:
        return {}

    def performance() -> dict[str, int]:
        return {}
