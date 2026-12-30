"""Decode what a Windows console tool wrote (PowerShell uses the console code page)."""
from __future__ import annotations


def console_text(raw: bytes | None) -> str:
    """NAVIG's decoder when it is installed; the OEM code page when running alone."""
    try:
        from navig.core.proc_text import decode_console_output
    except ImportError:  # standalone install
        return (raw or b"").decode("oem", "replace")
    return decode_console_output(raw)
