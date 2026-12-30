"""navig-proc — the operator's machine monitor, clean-room and local-only.

No Sysinternals code or binaries: process/port/startup data comes from psutil and
the Windows APIs; live file events from ``ReadDirectoryChangesW``; live process and
network events from sampling; signatures from ``WinVerifyTrust``. The package is
navig-free so it installs and runs standalone, and the same Typer app is mounted as
``navig proc`` when navig is present.
"""
from __future__ import annotations

__version__ = "0.2.0"
__all__ = ["__version__"]
