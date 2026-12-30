"""Video Lab commands.

  navig video tighten talk.mp4                         fillers + long pauses out, picture and sound together
  navig video captions talk.mp4 --style box --translate fr   word-timed captions, SRT/VTT, burned in
  navig video reframe talk.mp4 --to 9:16               vertical crop that follows the speaker
  navig video beat-cut clips/ --music track.mp3        a montage cut on the beat
  navig video broll talk.mp4 [--generate --allow-cloud]   cutaway ideas (and shots)
  navig video color-match b.mp4 --ref a.mp4            give one shot the colour of another
  navig video recap long.mp4 --seconds 60              the liveliest minute
  navig video stabilize shaky.mp4 [--deflicker]        steadier picture, measured
  navig video export-check clip.mp4 --for tiktok [--fix]   platform spec, pass/fail
  navig video variant master.mp4 --lang fr              one distinct file per network
  navig video take take.mp4 --langs fr,ru,en --voice architect   one take -> every network x language
  navig video lipsync dubbed.mp4 --allow-cloud         mouth re-timed to the dub

Mounted on ``video_app`` by import side-effect from ``video.py``, like ``cut``.
"""

from __future__ import annotations

import json as _json
from pathlib import Path
from typing import Optional

import typer
from navig_sdk import console as ch

from navig_video._typed_path import resolve_user_path
from navig_video.commands.video import video_app


def _src(p: Path) -> Path:
    src = resolve_user_path(p)
    if not src.exists():
        ch.error(f"Not found: {src}", "A relative path resolves against the directory you typed it in.")
        raise typer.Exit(2)
    return src


def _out(out: Optional[Path]) -> Optional[Path]:
    return resolve_user_path(out) if out else None


def _lab():
    """The video lab needs navig-audio + navig-media-core (the render extra) — say so cleanly."""
    try:
        import navig_audio  # noqa: F401
        import navig_media_core  # noqa: F401
    except ImportError as exc:
        ch.error("The video lab needs the render engines", 'install them with: pip install "navig-video[render]"')
        raise typer.Exit(1) from exc
    from navig_video.lab.common import VideoLabError

    return VideoLabError


def _fail(title: str, exc: Exception, usage: tuple[str, ...] = ("allow cloud", "is one of", "strength is")) -> None:
    ch.error(title, str(exc))
    raise typer.Exit(2 if any(w in str(exc) for w in usage) else 1)


def _emit(obj, as_json: bool) -> bool:
    if as_json:
        ch.raw_print(_json.dumps(obj.to_dict(), indent=2, ensure_ascii=False))
    return as_json


@video_app.command("tighten")
def video_tighten(
    video: Path = typer.Argument(..., help="A talking-head video (left untouched)."),
    max_pause: float = typer.Option(0.8, "--max-pause", help="Pauses longer than this (s) are shortened."),
    keep_pause: float = typer.Option(0.25, "--keep-pause", help="How much of a long pause is kept (s)."),
    no_fillers: bool = typer.Option(False, "--no-fillers", help="Leave um / uh in."),
    dry_run: bool = typer.Option(False, "--dry-run", help="List the cuts; render nothing."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """✂️ Cut fillers and long pauses from picture and sound together."""
    err = _lab()
    from navig_video.lab.tighten import tighten

    try:
        res = tighten(_src(video), max_pause=max_pause, keep_pause=keep_pause, fillers=not no_fillers, out_dir=_out(out),
                      dry_run=dry_run)
    except err as exc:
        _fail("Tighten failed", exc)
    if _emit(res, as_json):
        return
    ch.info(f"{len(res.cuts)} cut(s) · {res.removed_s:.1f} s of {res.duration_before:.0f} s · {len(res.kept_spans)} piece(s) kept")
    if res.output:
        ch.success(f"Saved {res.output} ({res.duration_after:.1f} s)")
    elif not res.cuts:
        ch.info("Nothing to cut.")


@video_app.command("captions")
def video_captions(
    video: Path = typer.Argument(..., help="The video to caption."),
    style: str = typer.Option("plain", "--style", "-s", help="plain · box · kinetic"),
    translate: Optional[str] = typer.Option(None, "--translate", "-t", help="Also a translated track (language code, e.g. fr)."),
    no_burn: bool = typer.Option(False, "--no-burn", help="Write SRT/VTT only."),
    language: Optional[str] = typer.Option(None, "--language", "-l", help="Spoken language (default: detect)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """💬 Word-timed captions (SRT · VTT · burned in), optionally translated."""
    err = _lab()
    from navig_video.lab.captions import captions

    try:
        res = captions(_src(video), style=style, translate=translate, burn=not no_burn, out_dir=_out(out), language=language)
    except err as exc:
        _fail("Captions failed", exc)
    if _emit(res, as_json):
        return
    ch.success(f"{res.cues} captions ({res.language})")
    for k, v in res.files.items():
        ch.dim(f"{k}: {v}")


@video_app.command("reframe")
def video_reframe(
    video: Path = typer.Argument(..., help="A widescreen video."),
    to: str = typer.Option("9:16", "--to", help="9:16 · 1:1 · 4:5"),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """📱 Reframe to vertical, following whoever is speaking."""
    err = _lab()
    from navig_video.lab.reframe import reframe

    try:
        res = reframe(_src(video), to=to, out_dir=_out(out))
    except err as exc:
        _fail("Reframe failed", exc)
    if _emit(res, as_json):
        return
    ch.success(f"Saved {res.output}")
    ch.dim(f"faces in {res.faces_seen_pct:.0f}% of samples ({res.detector}) · {res.switches} speaker switch(es)")


@video_app.command("beat-cut")
def video_beat_cut(
    clips: Path = typer.Argument(..., help="A folder of clips (or one clip)."),
    music: Path = typer.Option(..., "--music", "-m", help="The track to cut to."),
    beats_per_shot: int = typer.Option(4, "--beats", min=1, max=32, help="Beats per shot."),
    seconds: Optional[float] = typer.Option(None, "--seconds", help="Montage length (default: the whole track)."),
    vertical: bool = typer.Option(False, "--vertical", help="1080x1920 instead of 1920x1080."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🥁 A montage whose cuts land on the beat."""
    err = _lab()
    from navig_video.lab.beatcut import beat_cut

    try:
        res = beat_cut(_src(clips), _src(music), beats_per_shot=beats_per_shot, seconds=seconds,
                       size=(1080, 1920) if vertical else (1920, 1080), out_dir=_out(out))
    except err as exc:
        _fail("Beat cut failed", exc)
    if _emit(res, as_json):
        return
    ch.success(f"Saved {res.output} — {len(res.shots)} shots at {res.bpm:g} BPM, a cut every {beats_per_shot} beats")


@video_app.command("broll")
def video_broll(
    video: Path = typer.Argument(..., help="A narrated video."),
    count: int = typer.Option(4, "--count", "-n", min=1, max=8),
    generate: bool = typer.Option(False, "--generate", help="Generate the shots and lay them in (billed)."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Needed for --generate."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🎞 Cutaway ideas where the narration names something — and, with --generate, the shots."""
    err = _lab()
    from navig_video.lab.broll import broll

    try:
        res = broll(_src(video), count=count, generate=generate, allow_cloud=allow_cloud, out_dir=_out(out))
    except err as exc:
        _fail("B-roll failed", exc)
    if _emit(res, as_json):
        return
    table = ch.create_table(columns=[{"name": "at", "no_wrap": True, "justify": "right"}, {"name": "for", "no_wrap": True},
                                     {"name": "show"}])
    for s in res.suggestions:
        table.add_row(f"{s.at:.1f}s", f"{s.seconds:.1f}s", s.what)
    ch.print_table(table)
    if res.output:
        ch.success(f"Saved {res.output} (cutaways are AI-generated)")
    else:
        ch.info("Next: the same command with --generate --allow-cloud")


@video_app.command("color-match")
def video_color_match(
    video: Path = typer.Argument(..., help="The shot to grade (or a picture)."),
    ref: Path = typer.Option(..., "--ref", "-r", help="The shot (or picture) whose colour to match."),
    strength: float = typer.Option(0.8, "--strength", "-s", min=0.05, max=1.0),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🎨 Give one shot the colour of another (a reusable .cube LUT too)."""
    err = _lab()
    from navig_video.lab.colormatch import color_match

    try:
        res = color_match(_src(video), _src(ref), strength=strength, out_dir=_out(out))
    except err as exc:
        _fail("Colour match failed", exc)
    if _emit(res, as_json):
        return
    ch.success(f"Saved {res.output}")
    ch.dim(f"colour distance ΔE {res.delta_e_before:.1f} → {res.delta_e_after:.1f} · LUT {res.lut}")


@video_app.command("recap")
def video_recap(
    video: Path = typer.Argument(..., help="A long video."),
    seconds: float = typer.Option(60.0, "--seconds", "-s", min=5),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """⏱ The liveliest moments, cut into a short recap."""
    err = _lab()
    from navig_video.lab.recap import recap

    try:
        res = recap(_src(video), seconds=seconds, out_dir=_out(out))
    except err as exc:
        _fail("Recap failed", exc, ("must be shorter",))
    if _emit(res, as_json):
        return
    for m in res.moments:
        ch.dim(f"{m.start:>7.1f}–{m.end:.1f}s  score {m.score:.2f}")
    ch.success(f"Saved {res.output} ({res.seconds:.0f} s)")


@video_app.command("stabilize")
def video_stabilize(
    video: Path = typer.Argument(..., help="A shaky (or flickering) clip."),
    smoothing: int = typer.Option(30, "--smoothing", min=5, max=200, help="Frames the camera path is smoothed over."),
    deflicker: bool = typer.Option(False, "--deflicker", help="Also even out frame-to-frame brightness."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🧘 Steadier picture (and no flicker), measured before and after."""
    err = _lab()
    from navig_video.lab.stabilize import stabilize

    try:
        res = stabilize(_src(video), smoothing=smoothing, deflicker=deflicker, out_dir=_out(out))
    except err as exc:
        _fail("Stabilise failed", exc)
    if _emit(res, as_json):
        return
    ch.success(f"Saved {res.output}")
    ch.dim(f"shake {res.before.shake_px:.1f} → {res.after.shake_px:.1f} px · flicker {res.before.flicker:.2f} → {res.after.flicker:.2f}")


@video_app.command("export-check")
def video_export_check(
    video: Path = typer.Argument(..., help="The video to deliver."),
    platform: str = typer.Option(..., "--for", "-p", help="tiktok · reels · shorts · youtube · instagram-feed · square · broadcast"),
    fix: bool = typer.Option(False, "--fix", help="Write a copy that passes."),
    pad: bool = typer.Option(False, "--pad", help="With --fix: keep the whole picture (bars) instead of cropping."),
    safe_areas: bool = typer.Option(False, "--safe-areas", help="Also save a frame with the platform's UI zones drawn on."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """📦 Size, frame rate, codecs, length, safe areas and loudness for one platform."""
    err = _lab()
    from navig_video.lab.export import check, fix as do_fix, preview

    src = _src(video)
    try:
        rep = do_fix(src, platform, pad=pad, out_dir=_out(out)) if fix else check(src, platform)
        if safe_areas:
            rep.preview = str(preview(Path(rep.output) if rep.output else src, platform, out_dir=_out(out)))
    except err as exc:
        _fail("Export check failed", exc)
    if as_json:
        ch.raw_print(_json.dumps(rep.to_dict(), indent=2, ensure_ascii=False))
        raise typer.Exit(0 if rep.ok else 1)
    table = ch.create_table(columns=[{"name": "check", "no_wrap": True}, {"name": "", "no_wrap": True},
                                     {"name": "is", "no_wrap": True}, {"name": "needs"}])
    for i in rep.items:
        table.add_row(i.id.replace("_", " "), "[green]●[/green]" if i.ok else "[red]✗[/red]", i.value, i.want)
    ch.print_table(table)
    for n in rep.notes:
        ch.dim(n)
    if rep.output:
        ch.success(f"Saved {rep.output}")
    if rep.preview:
        ch.dim(f"safe areas: {rep.preview}")
    if not rep.ok:
        if not fix:
            ch.info(f"Next: navig video export-check \"{video}\" --for {platform} --fix")
        raise typer.Exit(1)


@video_app.command("variant")
def video_variant(
    video: Path = typer.Argument(..., help="The edited master (one take, any size)."),
    platforms: Optional[str] = typer.Option(
        None, "--for", "-p",
        help="Comma list (default: tiktok,reels,shorts,story,youtube,instagram-feed). "
             "Also: square, broadcast."),
    lang: Optional[str] = typer.Option(None, "--lang", "-l", help="Language tag for the file names (fr, ru, en)."),
    pad: bool = typer.Option(False, "--pad", help="Keep the whole picture (bars) instead of cropping."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Folder (default: <master>-variants/ beside it)."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🎞 One master → a distinct, platform-passing file per destination."""
    err = _lab()
    from navig_video.lab.export import variant

    wanted = [p.strip() for p in platforms.split(",") if p.strip()] if platforms else None
    try:
        rep = variant(_src(video), wanted, lang=lang, pad=pad, out_dir=_out(out))
    except err as exc:
        _fail("Variant failed", exc)
    if as_json:
        ch.raw_print(_json.dumps(rep.to_dict(), indent=2, ensure_ascii=False))
        raise typer.Exit(0 if rep.ok else 1)
    table = ch.create_table(columns=[{"name": "destination", "no_wrap": True}, {"name": "", "no_wrap": True},
                                     {"name": "file"}, {"name": "failed checks"}])
    for o in rep.outputs:
        bad = ", ".join(i.id for i in o.items if not i.ok)
        table.add_row(o.platform, "[green]●[/green]" if o.ok else "[red]✗[/red]",
                      Path(o.output).name if o.output else "—", bad or "")
    ch.print_table(table)
    for n in rep.notes:
        ch.warning(n)
    if not rep.ok:
        raise typer.Exit(1)
    ch.success(f"{len(rep.outputs)} file(s) in {Path(rep.outputs[0].output).parent}")


@video_app.command("take")
def video_take(
    video: Path = typer.Argument(..., help="One recorded take (any size; vertical is the native case)."),
    langs: str = typer.Option("fr,ru,en", "--langs", "-l", help="Languages to cut, in order. The spoken one is added if missing."),
    source_lang: str = typer.Option("fr", "--source-lang", "-s", help="The language spoken in the take."),
    voice: str = typer.Option("raw", "--voice", help="Voice chain: raw, architect (−3 st deepen), ghost, haunt, radio."),
    look: Optional[str] = typer.Option(None, "--look", help="Picture look (navig pipeline looks): broadcast, operator, underground, found-footage."),
    platforms: Optional[str] = typer.Option(
        None, "--for", "-p", help="Comma list (default: tiktok,reels,shorts,story,youtube,instagram-feed)."),
    captions: str = typer.Option("kinetic", "--captions", help="kinetic (spoken words light up; translations boxed), box, plain, none."),
    brand_law: Optional[Path] = typer.Option(None, "--brand-law", help="JSON of words no caption may carry ({sealed,staff} or a list). Fails closed."),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Package folder (default: <take>-take/ beside it)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Say what would run and what is reused. Spends nothing."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🎙 One take → every network × language: words, translation, voice, look, captions, variants.

    Every model answer is kept as a file you can correct (``*.words.json``, ``*.<lang>.cues.json``);
    a re-run reuses your edits. Nothing is posted — each language ends at a ``.post.md`` sheet.

        navig video take desk.mp4 --langs fr,ru,en --voice architect
        navig video take desk.mp4 --brand-law brand-law.json --dry-run
    """
    err = _lab()
    from navig_video.lab.take import take

    wanted = [p.strip() for p in platforms.split(",") if p.strip()] if platforms else None
    try:
        rep = take(_src(video), langs=langs.split(","), source_lang=source_lang, voice=voice, look=look,
                   platforms=wanted, out_dir=_out(out), captions=captions, dry_run=dry_run,
                   brand_law=_src(brand_law) if brand_law else None)
    except err as exc:
        _fail("Take failed", exc, usage=("is one of", "one of", "unsupported language"))
    if as_json:
        ch.raw_print(_json.dumps(rep.to_dict(), indent=2, ensure_ascii=False))
        raise typer.Exit(0 if rep.ok else 1)
    if dry_run:
        for n in rep.notes:
            ch.info(n)
        ch.dim(f"would write to {rep.out_dir}")
        return
    table = ch.create_table(columns=[{"name": "lang", "no_wrap": True}, {"name": "", "no_wrap": True},
                                     {"name": "files"}, {"name": "sheet / blocked"}])
    for r in rep.langs:
        good = sum(1 for o in r.outputs if o["ok"])
        mark = "[red]✗[/red]" if (r.blocked or not r.ok) else "[green]●[/green]"
        table.add_row(r.lang, mark, f"{good}/{len(r.outputs)}",
                      "; ".join(r.blocked) if r.blocked else (Path(r.sheet).name if r.sheet else "—"))
    ch.print_table(table)
    for n in rep.notes:
        ch.dim(n)
    if not rep.ok:
        raise typer.Exit(1)
    ch.success(f"package ready in {rep.out_dir} — nothing was posted")


@video_app.command("lipsync")
def video_lipsync(
    video: Path = typer.Argument(..., help="The video (e.g. a dub from navig audio dub)."),
    audio: Optional[Path] = typer.Option(None, "--audio", help="The sound to sync to (default: the video's first track)."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Uploads picture and sound to Replicate (billed)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """👄 Re-time the speaker's mouth to new sound (LatentSync)."""
    err = _lab()
    from navig_video.lab.lipsync import lipsync

    try:
        res = lipsync(_src(video), audio=_src(audio) if audio else None, allow_cloud=allow_cloud, out_dir=_out(out))
    except err as exc:
        _fail("Lip-sync failed", exc)
    if _emit(res, as_json):
        return
    ch.success(f"Saved {res.output}")
    ch.dim(f"{res.duration_s:.1f} s video for {res.audio_s:.1f} s of sound · "
           f"{'in sync' if res.in_sync else 'length differs — check the end'} · the mouth movement is AI-generated")
