"""The shared console/host contract, with a local floor.

navig-sdk is what a NAVIG install provides (``ch.success``, ``command_name``). A dev checkout
or a standalone ``navig-deliverable`` install may not have it, and a CLI that refuses to start
because a convenience library is missing is a worse product than one with a small fallback —
the same reasoning as navig-notes' ``_typed_path`` shim.
"""

from __future__ import annotations

from typing import Any

try:  # inside NAVIG, or with navig-sdk installed
    from navig_sdk import console as ch  # type: ignore[no-redef]
    from navig_sdk.host import command_name  # type: ignore[no-redef]
except ImportError:  # standalone / dev checkout
    from rich.console import Console
    from rich.panel import Panel

    class _Console:
        """The handful of primitives this plugin actually calls."""

        def __init__(self) -> None:
            self.console = Console(highlight=False)

        def success(self, message: str) -> None:
            self.console.print(f"[green]●[/green] {message}")

        def error(self, message: str) -> None:
            self.console.print(f"[red]✗[/red] {message}")

        def warning(self, message: str) -> None:
            self.console.print(f"[yellow]![/yellow] {message}")

        def info(self, message: str) -> None:
            self.console.print(f"[dim]·[/dim] {message}")

        def panel(self, body: Any, title: str | None = None) -> None:
            self.console.print(Panel(body, title=title, border_style="dim"))

    ch = _Console()  # type: ignore[assignment]

    def command_name(verb: str, standalone: str | None = None) -> str:  # type: ignore[misc]
        import os
        import sys

        # Inside navig, the verb is `navig <verb>`; standalone, the console script.
        executable = os.path.basename(sys.argv[0] or "").lower()
        if executable.startswith("navig"):
            return f"navig {verb}"
        return standalone or f"navig-{verb}"


__all__ = ["ch", "command_name"]
