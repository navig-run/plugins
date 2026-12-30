"""Shared CLI plumbing: console, common options, container opening, honest exits."""

from __future__ import annotations

import json as jsonlib
import sys
from pathlib import Path
from typing import Annotated, Any

import typer

from .. import config as config_mod
from .. import keysource, paths
from ..container import Container
from ..errors import KdfError, LeaksError

# ── console ────────────────────────────────────────────────────────────────


class Console:
    """navig's console_helper inside navig, navig-sdk's stand-in on its own."""

    def __init__(self) -> None:
        try:
            from navig_sdk import console as ch  # noqa: PLC0415

            self._ch = ch
        except Exception:  # pragma: no cover - standalone without the SDK
            self._ch = None

    def _emit(self, fn: str, message: str, colour: str) -> None:
        target = getattr(self._ch, fn, None) if self._ch else None
        if callable(target):
            try:
                target(message)
                return
            except Exception:
                pass
        typer.secho(message, fg=colour)

    def success(self, message: str) -> None:
        self._emit("success", message, typer.colors.GREEN)

    def error(self, message: str) -> None:
        self._emit("error", message, typer.colors.RED)

    def warning(self, message: str) -> None:
        self._emit("warning", message, typer.colors.YELLOW)

    def info(self, message: str) -> None:
        self._emit("info", message, typer.colors.CYAN)

    def plain(self, message: str = "") -> None:
        typer.echo(message)

    def dim(self, message: str) -> None:
        typer.secho(message, fg=typer.colors.BRIGHT_BLACK)

    def table(self, columns: list[str], rows: list[list[Any]], *, title: str | None = None) -> None:
        from rich.console import Console as RichConsole  # noqa: PLC0415
        from rich.table import Table  # noqa: PLC0415

        table = Table(title=title, box=None, show_header=True, padding=(0, 2), header_style="bold")
        for column in columns:
            table.add_column(column, no_wrap=column.lower() not in {"path", "detail", "reason"})
        for row in rows:
            table.add_row(*[str(cell) for cell in row])
        RichConsole().print(table)


console = Console()


# ── options ────────────────────────────────────────────────────────────────

DbOption = Annotated[
    str | None,
    typer.Option("--db", help="Container path (default: ~/.navig/leaks/leaks.csdb)."),
]
PassphraseStdinOption = Annotated[
    bool,
    typer.Option("--passphrase-stdin", help="Read the passphrase from stdin (one line)."),
]
JsonOption = Annotated[bool, typer.Option("--json", help="Machine-readable JSON output.")]
QuietOption = Annotated[bool, typer.Option("--quiet", help="Only print the result line.")]
DryRunOption = Annotated[bool, typer.Option("--dry-run", help="Report what would happen; write nothing.")]


# ── exits ──────────────────────────────────────────────────────────────────


def fail(message: str, code: int = 1) -> None:
    """Print AND exit non-zero. Never call this and then return."""
    console.error(message)
    raise typer.Exit(code)


def fail_usage(message: str) -> None:
    fail(message, 2)


def guard(fn, *args, **kwargs):
    """Run a body, turning LeaksError into a printed, non-zero exit."""
    try:
        return fn(*args, **kwargs)
    except typer.Exit:
        raise
    except LeaksError as exc:
        fail(str(exc), exc.exit_code)
    except KeyboardInterrupt:  # pragma: no cover - interactive
        fail("interrupted", 130)


# ── config / container ─────────────────────────────────────────────────────


def load_config() -> config_mod.Config:
    try:
        return config_mod.Config.load_from_env_or_default()
    except Exception as exc:
        fail_usage(f"cannot read the config file: {exc}")


def resolve_db(db_flag: str | None) -> Path:
    cfg = load_config()
    if db_flag:
        target = paths.resolve_typed_path(db_flag).resolve()
    else:
        target = paths.resolve_db_path(None, cfg.storage.db_path)
    return target


def open_container(db_flag: str | None, *, passphrase_stdin: bool = False,
                   require: bool = True) -> tuple[Container, str]:
    cfg = load_config()
    path = resolve_db(db_flag)
    if not path.is_file():
        if require:
            fail_usage(
                f"no container at {path}. Create one with: navig leaks init --db \"{path}\""
            )
        raise typer.Exit(2)
    try:
        container, passphrase = keysource.open_container(
            path, passphrase_stdin=passphrase_stdin, policy=cfg.security.keyring
        )
    except KdfError as exc:
        fail(str(exc), 1)
    return container, passphrase


def container_size(container: Container) -> str:
    return human_bytes(container.size_bytes)


def human_bytes(size: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


# ── output ─────────────────────────────────────────────────────────────────


def emit_json(payload: Any) -> None:
    typer.echo(jsonlib.dumps(payload, indent=2, default=str))


def is_tty() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except Exception:  # pragma: no cover
        return False


class ProgressReporter:
    """Rich progress on a TTY, plain lines otherwise. Never fails an import."""

    def __init__(self, *, quiet: bool = False) -> None:
        self.quiet = quiet
        self._progress = None
        self._task = None
        self._plain_count = 0

    def __enter__(self) -> ProgressReporter:
        if self.quiet or not is_tty():
            return self
        try:
            from rich.progress import (  # noqa: PLC0415
                BarColumn,
                Progress,
                SpinnerColumn,
                TextColumn,
                TimeElapsedColumn,
            )

            self._progress = Progress(
                SpinnerColumn(),
                TextColumn("[bold]{task.description}"),
                BarColumn(),
                TextColumn("{task.fields[records]}"),
                TimeElapsedColumn(),
                transient=True,
            )
            self._progress.__enter__()
            self._task = self._progress.add_task("waiting", total=None, records="")
        except Exception:  # pragma: no cover - rich always ships with navig
            self._progress = None
        return self

    def __exit__(self, *exc: object) -> None:
        if self._progress is not None:
            try:
                self._progress.__exit__(*exc)  # type: ignore[arg-type]
            except Exception:
                pass
            self._progress = None

    def __call__(self, event: dict[str, Any]) -> None:
        if self.quiet:
            return
        kind = event.get("event")
        if (
            self._progress is not None
            and self._task is not None
            and kind in {"start", "progress", "done"}
        ):
            description = f"{event.get('path', '')}"[:70]
            self._progress.update(
                self._task,
                description=description,
                records=f"{int(event.get('records', 0)):,} rows"
                + (f" · {event.get('rate', 0):,}/s" if event.get("rate") else ""),
            )
            return
        if kind == "start":
            console.dim(
                f"→ {event.get('path')}  [{event.get('format')}/{event.get('encoding')}"
                f" · {event.get('leak_type')}]"
            )
        elif kind == "done":
            console.dim(
                f"  {int(event.get('records', 0)):,} rows · "
                f"{int(event.get('duplicates', 0)):,} duplicates · "
                f"{int(event.get('rejected', 0)):,} rejected · {event.get('status')}"
            )
        elif kind in {"skipped", "refused-member"}:
            console.dim(f"  skipped {event.get('path')}: {event.get('reason')}")
        elif kind == "failed":
            console.warning(f"  failed {event.get('path')}: {event.get('error')}")
        elif kind == "progress" and not is_tty():
            self._plain_count += 1
            if self._plain_count % 10 == 0:
                console.dim(
                    f"  … {int(event.get('records', 0)):,} rows, "
                    f"{human_bytes(float(event.get('bytes', 0)))} read"
                )
