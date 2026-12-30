"""``navig explore integrity`` — find damaged photos and videos, recover what can be.

  navig explore integrity scan D:/Photos              headers, end markers, video tails
  navig explore integrity scan D:/Photos --full       decode everything (slow)
  navig explore integrity repair D:/Photos --out E:/recovered            dry run
  navig explore integrity repair broken.mp4 --out E:/recovered --apply   write copies
"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from navig_explore._typed_path import resolve_user_path
from navig_explore.commands.explore import CMD, explore_app
from navig_sdk import console as ch

integrity_app = typer.Typer(
    name="integrity",
    help="🩺 Find damaged photos and videos by content; recover copies without touching originals.",
    no_args_is_help=True,
)
explore_app.add_typer(integrity_app, name="integrity")


@integrity_app.command("scan")
def integrity_scan_cmd(
    target: str = typer.Argument(..., help="Folder (scanned recursively) or one file."),
    full: bool = typer.Option(False, "--full", help="Decode every pixel and frame (reads everything)."),
    types: str = typer.Option("all", "--type", help="all, image or video."),
    state: Path = typer.Option(None, "--state", help="Resume log folder (default: <folder>/.mediaexplorer/integrity)."),
    rescan: bool = typer.Option(False, "--rescan", help="Ignore earlier results."),
    limit: int = typer.Option(0, "--limit", min=0, help="Check at most this many new files this run."),
    workers: int = typer.Option(1, "--workers", min=1, max=16,
                                help="Parallel files. Keep 1 on a spinning or USB disk."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable report."),
) -> None:
    """Check photos and videos. Exit 1 when something is damaged. Read-only apart from the resume log."""
    from navig_explore.integrity import scan

    root = resolve_user_path(target).expanduser()
    if not root.exists():
        ch.error(f"No such file or folder: {root}")
        raise typer.Exit(2)
    if types not in ("all", "image", "video"):
        ch.error("--type is all, image or video")
        raise typer.Exit(2)

    def progress(done: int, total: int) -> None:
        if not as_json and done % 500 == 0:
            ch.dim(f"  {done:,}/{total:,}")

    try:
        report = scan(root, full=full, state_dir=resolve_user_path(state) if state else None,
                      types=types, limit=limit, workers=workers, rescan=rescan, progress=progress)
    except KeyboardInterrupt:
        ch.warning("Interrupted", "finished files are recorded; run the same command to continue")
        raise typer.Exit(130) from None
    if as_json:
        ch.raw_print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        if report["findings"]:
            table = ch.Table(box=None, show_header=True, padding=(0, 2))
            table.add_column("Status", no_wrap=True)
            table.add_column("File", overflow="fold")
            table.add_column("Detail")
            for f in report["findings"][:50]:
                table.add_row(f["status"], f["path"], f["detail"])
            ch.console.print(table)
            if len(report["findings"]) > 50:
                ch.dim(f"  … {len(report['findings']) - 50} more (use --json)")
        counts = " · ".join(f"{k} {v}" for k, v in sorted(report["counts"].items()))
        head = f"{report['files']} file(s), {report['damaged']} damaged ({report['mode']})"
        (ch.warning if report["damaged"] else ch.success)(head, counts or "nothing to check")
        if report["damaged"]:
            ch.dim(f"Next: {CMD} integrity repair \"{root}\" --out <folder>")
    if report["damaged"]:
        raise typer.Exit(1)


@integrity_app.command("repair")
def integrity_repair_cmd(
    target: str = typer.Argument(..., help="A damaged file, or a folder that was scanned."),
    out: Path = typer.Option(..., "--out", help="Where recovered copies are written."),
    state: Path = typer.Option(None, "--state", help="The scan's resume log folder."),
    apply: bool = typer.Option(False, "--apply", help="Write the copies (default: dry run)."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable report."),
) -> None:
    """Recover embedded JPEGs, fused videos and wrong extensions as copies; originals are only read."""
    from navig_explore.integrity import DAMAGED, SUSPECT, default_state_dir, load_state, repair

    root = resolve_user_path(target).expanduser()
    out_dir = resolve_user_path(out).expanduser()
    if root.is_file():
        sources = [root]
    elif root.is_dir():
        records = load_state(resolve_user_path(state) if state else default_state_dir(root))
        if not records:
            ch.error("No scan results for this folder", f"run {CMD} integrity scan first")
            raise typer.Exit(2)
        sources = sorted(Path(r.path) for r in records.values()
                         if r.status in DAMAGED | SUSPECT and Path(r.path).is_file())
    else:
        ch.error(f"No such file or folder: {root}")
        raise typer.Exit(2)

    results, failed = [], 0
    for source in sources:
        try:
            results.append(repair(source, out_dir, apply=apply))
        except OSError as exc:
            failed += 1
            results.append({"source": str(source), "action": "failed", "outputs": [], "detail": str(exc)[:200]})
    recoverable = [r for r in results if r["action"] not in ("none", "failed")]
    if as_json:
        ch.raw_print(json.dumps({"applied": apply, "results": results}, indent=2, ensure_ascii=False))
    else:
        table = ch.Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Action", no_wrap=True)
        table.add_column("File", overflow="fold")
        table.add_column("Detail")
        for r in results[:50]:
            table.add_row(r["action"], r["source"], r["detail"])
        ch.console.print(table)
        ch.success(f"{len(recoverable)} of {len(results)} file(s) recoverable",
                   f"copies in {out_dir}" if apply else "dry run — add --apply to write the copies")
    if failed:
        raise typer.Exit(1)
