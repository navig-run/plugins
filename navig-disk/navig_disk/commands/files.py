"""``navig disk move|trash|restore|tree``. Previews by default; ``--apply`` changes files."""
from __future__ import annotations

from typing import Annotated, Optional

import typer
from rich.markup import escape
from rich.table import Table

from navig_disk import fsops, tree
from navig_disk.commands.disk import _console, _fail, _print_json, disk_app
from navig_disk.engine import fmt_bytes

_Apply = Annotated[bool, typer.Option("--apply", help="Do it (default: preview only).")]
_Json = Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")]
_Verify = Annotated[
    str,
    typer.Option("--verify", help="Across volumes: 'hash' (SHA-256, default) or 'size' (faster)."),
]


def _report(results: list[dict], apply: bool, as_json: bool, failed: list[str]) -> None:
    if as_json:
        _print_json({"applied": apply, "items": results, "errors": failed})
    else:
        if results:
            table = Table(box=None, show_header=True, padding=(0, 2))
            table.add_column("Id", no_wrap=True)
            table.add_column("Files", no_wrap=True, justify="right")
            table.add_column("Size", no_wrap=True, justify="right")
            table.add_column("Method", no_wrap=True)
            table.add_column("From -> to")
            for item in results:
                table.add_row(
                    item.get("id", "-"), str(item["files"]), fmt_bytes(item["bytes"]),
                    item["method"], escape(f"{item['source']} -> {item['dest']}"),
                )
            _console.print(table)
        for message in failed:
            _console.print(f"[red]✗[/red] {escape(message)}")
        if results:
            _console.print(
                "[dim]undo: `navig disk restore <id> --apply`[/dim]" if apply
                else "[yellow]preview only[/yellow] [dim]- add --apply to do it[/dim]"
            )
    if failed:
        raise typer.Exit(1)


def _check_mode(verify: str) -> None:
    if verify not in fsops.VERIFY_MODES:
        _fail("--verify must be 'hash' or 'size'")


@disk_app.command("move")
def move_cmd(
    source: Annotated[str, typer.Argument(help="File or folder to move.")],
    dest: Annotated[str, typer.Argument(help="New path (must not exist, or an empty folder).")],
    apply: _Apply = False,
    verify: _Verify = "hash",
    as_json: _Json = False,
) -> None:
    """Move a file or folder; the original goes only after the copy is verified."""
    _check_mode(verify)
    results, failed = [], []
    try:
        results.append(
            fsops.move(source, dest, verify=verify) if apply else fsops.plan_move(source, dest)
        )
    except fsops.MoveError as exc:
        failed.append(str(exc))
    _report(results, apply, as_json, failed)


@disk_app.command("trash")
def trash_cmd(
    paths: Annotated[list[str], typer.Argument(help="Files or folders to put in the trash.")],
    apply: _Apply = False,
    reason: Annotated[str, typer.Option("--reason", help="Note kept in the restore log.")] = "",
    verify: _Verify = "hash",
    as_json: _Json = False,
) -> None:
    """Move to a recoverable trash on the same volume, with a restore log."""
    _check_mode(verify)
    results, failed = [], []
    for path in paths:
        try:
            results.append(
                fsops.trash(path, reason=reason, verify=verify) if apply else fsops.plan_trash(path)
            )
        except fsops.MoveError as exc:
            failed.append(str(exc))
    _report(results, apply, as_json, failed)


@disk_app.command("restore")
def restore_cmd(
    key: Annotated[Optional[str], typer.Argument(help="Id or original path. Omit to list.")] = None,
    apply: _Apply = False,
    verify: _Verify = "hash",
    as_json: _Json = False,
) -> None:
    """Put a moved or trashed item back; with no argument, list what can be restored."""
    _check_mode(verify)
    if key is None:
        records = [r for r in fsops.read_log() if not r["restored"]]
        if as_json:
            _print_json(records)
            return
        if not records:
            _console.print(f"[dim]nothing to restore ({escape(str(fsops.log_path()))})[/dim]")
            return
        table = Table(box=None, show_header=True, padding=(0, 2))
        for name in ("Id", "When", "Op", "Size"):
            table.add_column(name, no_wrap=True)
        table.add_column("Original path")
        for record in records:
            table.add_row(
                record["id"], record["when"], record["op"],
                fmt_bytes(record["bytes"]), escape(record["source"]),
            )
        _console.print(table)
        _console.print("[dim]next: `navig disk restore <id> --apply`[/dim]")
        return
    results, failed = [], []
    try:
        results.append(fsops.restore(key, apply=apply, verify=verify))
    except fsops.MoveError as exc:
        failed.append(str(exc))
    _report(results, apply, as_json, failed)


@disk_app.command("tree")
def tree_cmd(
    path: Annotated[str, typer.Argument(help="Folder to measure.")],
    exact: Annotated[
        bool, typer.Option("--exact", help="Count each hard-linked file once (opens every file).")
    ] = False,
    link_view: Annotated[
        Optional[list[str]],
        typer.Option("--link-view", help="Folder name that holds links (repeatable)."),
    ] = None,
    as_json: _Json = False,
) -> None:
    """Size of each folder below PATH; --exact gives the real, hard-link-aware total."""
    try:
        data = tree.measure(path, exact=exact, link_views=link_view or tree.LINK_VIEWS)
    except NotADirectoryError:
        _fail(f"not a folder: {escape(path)}")
    except OSError as exc:
        _fail(escape(str(exc)))
    if as_json:
        _print_json(data)
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Folder")
    table.add_column("Files", no_wrap=True, justify="right")
    table.add_column("Size", no_wrap=True, justify="right")
    if exact:
        table.add_column("Unique", no_wrap=True, justify="right")
        table.add_column("Linked", no_wrap=True, justify="right")
    table.add_column("Note", no_wrap=True)
    for row in data["rows"]:
        cells = [escape(row["folder"]), str(row["files"]), fmt_bytes(row["bytes"])]
        if exact:
            cells += [fmt_bytes(row["unique_bytes"]), str(row["linked_files"])]
        table.add_row(*cells, "link view" if row["link_view"] else "")
    _console.print(table)
    total = data["total"]
    _console.print(f"apparent: {total['files']} files, {fmt_bytes(total['bytes'])}")
    if exact:
        _console.print(
            f"[green]unique:[/green] {fmt_bytes(total['unique_bytes'])} "
            f"({total['linked_files']} hard links to content already counted)"
        )
    elif any(r["link_view"] for r in data["rows"]):
        _console.print(
            "[yellow]link views present, the apparent size is inflated[/yellow] "
            "[dim]- re-run with --exact[/dim]"
        )
    if data["unreadable"]:
        _console.print(f"[yellow]{data['unreadable']} item(s) unreadable, not counted[/yellow]")
