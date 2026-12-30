"""Authenticode verification via ``WinVerifyTrust`` (ctypes, no dependency).

This is the clean-room replacement for what Process Explorer/Procmon show in their
"Verified"/"Company" columns: ask Windows itself whether a PE file's embedded
signature chains to a trusted root. No Sysinternals code is involved.
"""
from __future__ import annotations

import ctypes
import os
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional


@dataclass(frozen=True)
class Signature:
    status: str          # valid | unsigned | untrusted | invalid | missing | unsupported
    detail: str = ""     # the HRESULT in hex for non-zero results

    @property
    def signed(self) -> bool:
        return self.status == "valid"


# WinVerifyTrust result codes worth naming.
_TRUST_E_NOSIGNATURE = 0x800B0100
_TRUST_E_SUBJECT_FORM_UNKNOWN = 0x800B010C
_TRUST_E_PROVIDER_UNKNOWN = 0x800B0001
_CERT_E_UNTRUSTEDROOT = 0x800B0109
_CERT_E_CHAINING = 0x800B010A
_TRUST_E_EXPLICIT_DISTRUST = 0x800B0111

if os.name == "nt":  # pragma: no cover - Windows-only API
    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    _WINTRUST_ACTION_GENERIC_VERIFY_V2 = _GUID(
        0x00AAC56B, 0xCD44, 0x11D0,
        (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE),
    )

    class _WINTRUST_FILE_INFO(ctypes.Structure):
        _fields_ = [
            ("cbStruct", wintypes.DWORD),
            ("pcwszFilePath", wintypes.LPCWSTR),
            ("hFile", wintypes.HANDLE),
            ("pgKnownSubject", ctypes.POINTER(_GUID)),
        ]

    class _WINTRUST_DATA(ctypes.Structure):
        _fields_ = [
            ("cbStruct", wintypes.DWORD),
            ("pPolicyCallbackData", ctypes.c_void_p),
            ("pSIPClientData", ctypes.c_void_p),
            ("dwUIChoice", wintypes.DWORD),
            ("fdwRevocationChecks", wintypes.DWORD),
            ("dwUnionChoice", wintypes.DWORD),
            ("pFile", ctypes.c_void_p),
            ("dwStateAction", wintypes.DWORD),
            ("hWVTStateData", wintypes.HANDLE),
            ("pwszURLReference", wintypes.LPWSTR),
            ("dwProvFlags", wintypes.DWORD),
            ("dwUIContext", wintypes.DWORD),
            ("pSignatureSettings", ctypes.c_void_p),
        ]

    _wintrust = ctypes.WinDLL("wintrust", use_last_error=True)
    _wintrust.WinVerifyTrust.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
    ]
    _wintrust.WinVerifyTrust.restype = ctypes.c_long

    _WTD_UI_NONE = 2
    _WTD_CHOICE_FILE = 1
    _WTD_STATEACTION_VERIFY = 1
    _WTD_STATEACTION_CLOSE = 2
    _WTD_REVOKE_NONE = 0
    _WTD_CACHE_ONLY_URL_RETRIEVAL = 0x00010000


def _verify(path: str) -> Signature:  # pragma: no cover - Windows-only
    if os.name != "nt":
        return Signature("unsupported")
    if not os.path.isfile(path):
        return Signature("missing")
    file_info = _WINTRUST_FILE_INFO()
    file_info.cbStruct = ctypes.sizeof(_WINTRUST_FILE_INFO)
    file_info.pcwszFilePath = path
    file_info.hFile = None
    file_info.pgKnownSubject = None

    data = _WINTRUST_DATA()
    data.cbStruct = ctypes.sizeof(_WINTRUST_DATA)
    data.dwUIChoice = _WTD_UI_NONE
    data.fdwRevocationChecks = _WTD_REVOKE_NONE
    data.dwUnionChoice = _WTD_CHOICE_FILE
    data.pFile = ctypes.cast(ctypes.pointer(file_info), ctypes.c_void_p)
    data.dwStateAction = _WTD_STATEACTION_VERIFY
    data.dwProvFlags = _WTD_CACHE_ONLY_URL_RETRIEVAL
    data.dwUIContext = 0

    try:
        result = _wintrust.WinVerifyTrust(
            wintypes.HWND(-1),
            ctypes.byref(_WINTRUST_ACTION_GENERIC_VERIFY_V2),
            ctypes.byref(data),
        )
    except OSError:
        return Signature("unsupported", "WinVerifyTrust failed to load")
    finally:
        data.dwStateAction = _WTD_STATEACTION_CLOSE
        try:
            _wintrust.WinVerifyTrust(
                wintypes.HWND(-1),
                ctypes.byref(_WINTRUST_ACTION_GENERIC_VERIFY_V2),
                ctypes.byref(data),
            )
        except OSError:
            pass

    code = result & 0xFFFFFFFF
    if code == 0:
        return Signature("valid")
    if code in (_TRUST_E_NOSIGNATURE, _TRUST_E_SUBJECT_FORM_UNKNOWN):
        return Signature("unsigned", f"0x{code:08X}")
    if code in (_CERT_E_UNTRUSTEDROOT, _CERT_E_CHAINING, _TRUST_E_EXPLICIT_DISTRUST):
        return Signature("untrusted", f"0x{code:08X}")
    if code in (_TRUST_E_PROVIDER_UNKNOWN,):
        return Signature("unsupported", f"0x{code:08X}")
    return Signature("invalid", f"0x{code:08X}")


@lru_cache(maxsize=4096)
def verify(path: str) -> Signature:
    """Cached Authenticode verdict for *path* ('' when the process has no exe)."""
    if not path:
        return Signature("missing")
    try:
        return _verify(os.path.abspath(path))
    except Exception:  # never let a signature probe take a scan down
        return Signature("invalid", "probe failed")


def signer_name(path: str) -> Optional[str]:
    """Best-effort subject name for one file, via the OS (PowerShell). Slow — use sparingly."""
    if os.name != "nt" or not path:
        return None
    try:
        import subprocess

        from .console import console_text

        script = (
            "$s = Get-AuthenticodeSignature -LiteralPath $env:NAVIG_SIGN_PATH; "
            "if ($s.SignerCertificate) { $s.SignerCertificate.GetNameInfo('SimpleName', $false) }"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            timeout=20,
            env={**os.environ, "NAVIG_SIGN_PATH": path},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        name = console_text(proc.stdout).strip()
        return name or None
    except Exception:
        return None


def verify_all(paths: Iterable[str]) -> None:
    """Fill the :func:`verify` cache for many files at once.

    Windows hashes the whole file, so hundreds of programs one after another take minutes."""
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(verify, {p for p in paths if p}))
