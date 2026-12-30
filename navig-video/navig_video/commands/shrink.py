"""``navig video shrink | convert | thumb`` — mounted on ``video_app``.

  navig video shrink D:/clips                    what would be re-encoded (dry run)
  navig video shrink D:/clips --apply            write <name>.hevc.<ext> beside each original
  navig video shrink D:/clips --apply --replace  originals go to .trash/, copies take their names
  navig video convert talk.mkv --to mp4
  navig video thumb talk.mp4 --at 12
"""

from __future__ import annotations

import json as _json
from dataclasses import asdict
from pathlib import Path
from typing import Optional

import typer

from navig_sdk import console as ch
from navig_video._typed_path import resolve_user_path
from navig_video.commands.video import video_app


def _source(value: Path) -> Path:
    path = resolve_user_path(value)
    if not path.exists():
        ch.error(f"No such file or folder: {path}")
        raise typer.Exit(2)
    return path


@video_app.command("shrink")
def video_shrink(
    target: Path = typer.Argument(..., help="A video, or a folder (searched recursively)."),
    apply: bool = typer.Option(False, "--apply", help="Encode (default: only list candidates)."),
    replace: bool = typer.Option(False, "--replace", help="Move originals to the trash and keep the copy under their name."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Put copies here instead of beside the originals."),
    trash: Optional[Path] = typer.Option(None, "--trash", help="Where replaced originals go (default: <folder>/.trash/video-shrink)."),
    quality: int = typer.Option(26, "--quality", "-q", min=0, max=51, help="CRF / CQ: lower is better and bigger."),
    encoder: str = typer.Option("auto", "--encoder", help="auto, nvenc or x265."),
    preset: Optional[str] = typer.Option(None, "--preset", help="Encoder preset."),
    min_mb: float = typer.Option(20.0, "--min-mb", min=0, help="Skip smaller files."),
    min_mbps: float = typer.Option(3.0, "--min-mbps", min=0, help="Skip lower bitrates."),
    allow_drop: bool = typer.Option(False, "--allow-drop", help="With --replace: accept losing data and cover streams."),
    limit: int = typer.Option(0, "--limit", min=0, help="Encode at most this many files."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🗜 Re-encode to HEVC when it saves space; duration, streams and a full decode are checked."""
    from navig_video.shrink import ShrinkError, shrink

    if replace and out:
        ch.error("--replace and --out do not go together")
        raise typer.Exit(2)
    path = _source(target)
    try:
        items = shrink(path, apply=apply, replace=replace,
                       out_dir=resolve_user_path(out) if out else None,
                       trash=resolve_user_path(trash) if trash else None, quality=quality, encoder=encoder,
                       preset=preset, min_mb=min_mb, min_mbps=min_mbps, allow_drop=allow_drop, limit=limit,
                       progress=None if as_json else lambda p: ch.info(f"Encoding {p.name} …"))
    except ShrinkError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from None
    saved = sum(i.before - i.after for i in items if i.status in ("shrunk", "replaced"))
    failed = sum(1 for i in items if i.status == "failed")
    if as_json:
        ch.raw_print(_json.dumps({"applied": apply, "saved_bytes": saved, "items": [asdict(i) for i in items]},
                                 indent=2, ensure_ascii=False))
    else:
        table = ch.Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Status", no_wrap=True)
        table.add_column("MB", no_wrap=True, justify="right")
        table.add_column("File")
        table.add_column("Detail")
        for i in items:
            table.add_row(i.status, f"{i.before / 1048576:,.0f}", Path(i.path).name, i.detail)
        ch.console.print(table)
        if not apply:
            todo = sum(1 for i in items if i.status == "would-encode")
            ch.info(f"{todo} file(s) to encode — dry run, add --apply")
        else:
            ch.success(f"Saved {saved / 1048576:,.0f} MB", f"{failed} failed" if failed else "")
    if failed:
        raise typer.Exit(1)


@video_app.command("convert")
def video_convert(
    file: Path = typer.Argument(..., help="The video to convert."),
    to: str = typer.Option("mp4", "--to", help="mp4, mov, mkv or webm."),
    crf: Optional[int] = typer.Option(None, "--crf", min=0, max=63),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder."),
) -> None:
    """Write a copy in another container; the source is left alone."""
    from navig_video.shrink import ShrinkError, transcode

    try:
        target = transcode(_source(file), to, crf=crf, out_dir=resolve_user_path(out) if out else None)
    except ShrinkError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from None
    ch.success(f"Saved {target}")


@video_app.command("thumb")
def video_thumb(
    file: Path = typer.Argument(..., help="The video."),
    at: float = typer.Option(5.0, "--at", min=0, help="Seconds into the video."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="JPEG to write (default: beside the video)."),
) -> None:
    """Grab one frame as a JPEG."""
    from navig_video.shrink import ShrinkError, thumbnail

    try:
        target = thumbnail(_source(file), at=at, output=resolve_user_path(out) if out else None)
    except ShrinkError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from None
    ch.success(f"Saved {target}")
