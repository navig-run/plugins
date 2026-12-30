"""``navig audio lyrics`` and ``navig audio merge``.

  navig audio lyrics transcribe songs/                    local draft beside each track
  navig audio lyrics transcribe song.mp3 --allow-cloud    second opinion from the Whisper API
  navig audio lyrics find lyric.md --in takes/            which recording is this lyric?
  navig audio merge "My Book"                             join parts losslessly
  navig audio merge ./library --books                     one file per subfolder
"""

from __future__ import annotations

import json as _json
from pathlib import Path
from typing import Optional

import typer

from navig_audio._typed_path import resolve_user_path
from navig_audio.commands.audio import audio_app
from navig_sdk import console as ch
from navig_sdk.host import cache_dir

lyrics_app = typer.Typer(name="lyrics", help="🎤 Draft lyrics from sung audio; find the recording of a lyric.",
                         no_args_is_help=True)
audio_app.add_typer(lyrics_app, name="lyrics")


def _cache() -> Path:
    return Path(cache_dir()) / "lyrics"


@lyrics_app.command("transcribe")
def lyrics_transcribe(
    targets: list[Path] = typer.Argument(..., help="Audio files or folders."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Transcript folder (default: beside each track)."),
    language: Optional[str] = typer.Option(None, "--lang", help="Language code; detected when omitted."),
    model: str = typer.Option("large-v3", "--model", help="Local faster-whisper model."),
    separate: Optional[bool] = typer.Option(None, "--separate/--no-separate",
                                            help="Transcribe the vocal stem (default: yes when Demucs is installed)."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Also use the Whisper API (uploads audio, billed)."),
    redo: bool = typer.Option(False, "--redo", help="Transcribe again; earlier transcripts are kept."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Write <track>.transcript.md with each line marked by how far it can be trusted."""
    from navig_audio import lyrics as L

    try:
        files = L.audio_files([resolve_user_path(t) for t in targets])
    except L.LyricsError as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from None
    if not files:
        ch.error("No audio files found")
        raise typer.Exit(1)
    results = L.transcribe_all(
        files, _cache(), out_dir=resolve_user_path(out) if out else None, language=language, model=model,
        separate=L.can_separate() if separate is None else separate, cloud=allow_cloud, redo=redo,
        progress=None if as_json else lambda p: ch.info(f"Listening to {p.name} …"))
    if as_json:
        ch.raw_print(_json.dumps(results, indent=2, ensure_ascii=False))
    else:
        table = ch.Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Status", no_wrap=True)
        table.add_column("Track")
        table.add_column("Detail")
        for r in results:
            table.add_row(r["status"], Path(r["audio"]).name, r["detail"])
        ch.console.print(table)
    if any(r["status"] == "failed" for r in results):
        raise typer.Exit(1)


@lyrics_app.command("find")
def lyrics_find(
    lyrics: list[Path] = typer.Argument(None, help="Lyric files or folders."),
    within: list[Path] = typer.Option([], "--in", help="Audio file or folder to search (repeatable)."),
    listing: Optional[Path] = typer.Option(None, "--list", help="Text file with one audio path per line."),
    model: str = typer.Option("large-v3", "--model", help="Local faster-whisper model."),
    separate: Optional[bool] = typer.Option(None, "--separate/--no-separate"),
    min_shared: int = typer.Option(3, "--min-shared", min=1, help="Shared three-word phrases that count as a match."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Listen to recordings (locally, cached) and report which share phrases with a lyric."""
    from navig_audio import lyrics as L

    targets = [resolve_user_path(p) for p in within]
    try:
        if listing:
            targets += [resolve_user_path(line.strip()) for line in
                        resolve_user_path(listing).read_text(encoding="utf-8-sig").splitlines() if line.strip()]
        if not lyrics or not targets:
            ch.error("Give a lyric, and audio with --in or --list")
            raise typer.Exit(2)
        report = L.find(
            [resolve_user_path(p) for p in lyrics], L.audio_files(targets), _cache(), model=model,
            separate=L.can_separate() if separate is None else separate, min_shared=min_shared,
            progress=None if as_json else lambda p: ch.dim(f"  {p.name}"))
    except (L.LyricsError, OSError) as exc:
        ch.error(str(exc))
        raise typer.Exit(2) from None
    if as_json:
        ch.raw_print(_json.dumps(report, indent=2, ensure_ascii=False))
    else:
        if report["matches"]:
            table = ch.Table(box=None, show_header=True, padding=(0, 2))
            table.add_column("Phrases", no_wrap=True, justify="right")
            table.add_column("Lyric", no_wrap=True)
            table.add_column("Recording", overflow="fold")
            for m in report["matches"]:
                table.add_row(str(m["shared"]), Path(m["lyric"]).name, m["audio"])
            ch.console.print(table)
        ch.success(f"{len(report['matches'])} match(es) in {report['audio']} recording(s)",
                   f"{len(report['failed'])} could not be read" if report["failed"] else "")
    if report["failed"]:
        raise typer.Exit(1)


@audio_app.command("merge")
def audio_merge(
    folder: Path = typer.Argument(..., help="Folder holding the parts (or, with --books, folders of parts)."),
    books: bool = typer.Option(False, "--books", help="Join each subfolder into its own file."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Output folder (default: beside the parts folder)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be written."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """📚 Join split audio (audiobook chapters) losslessly, in natural order. Parts are kept."""
    from navig_audio import audiobook

    root = resolve_user_path(folder)
    if not root.is_dir():
        ch.error(f"Not a folder: {root}")
        raise typer.Exit(2)
    out_dir = resolve_user_path(out) if out else (root / "_merged" if books else None)
    folders = sorted((d for d in root.iterdir() if d.is_dir() and not d.name.startswith(("_", "."))),
                     key=audiobook.natural_key) if books else [root]
    results = []
    for item in folders:
        try:
            job = audiobook.plan(item, out_dir)
            status, output = "would-merge", job["output"]
            if output.exists():
                status = "exists"
            elif not dry_run:
                status, output = "merged", audiobook.merge(item, out_dir)
            results.append({"folder": str(item), "status": status, "output": str(output),
                            "detail": f"{len(job['parts'])} parts, {job['seconds'] / 60:.0f} min"})
        except (audiobook.MergeError, OSError) as exc:
            results.append({"folder": str(item), "status": "refused", "output": "", "detail": str(exc)[:200]})
    if as_json:
        ch.raw_print(_json.dumps(results, indent=2, ensure_ascii=False))
    else:
        table = ch.Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Status", no_wrap=True)
        table.add_column("Folder", no_wrap=True)
        table.add_column("Detail")
        for r in results:
            table.add_row(r["status"], Path(r["folder"]).name, r["detail"])
        ch.console.print(table)
    if not results or any(r["status"] == "refused" for r in results):
        raise typer.Exit(1)
