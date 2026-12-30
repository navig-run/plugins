"""Podcaster tools — chapters, level-speakers, fix-word, qa, debleed, highlights, ad-slot, sting.

  navig audio chapters episode.mp3                       chapters + show notes, embedded in a copy
  navig audio level-speakers episode.wav [--allow-cloud] every guest at the same loudness
  navig audio fix-word episode.wav --word Nikolay --say Nikolai --own-voice --allow-cloud
  navig audio qa episode.mp3                             pass/fail before you publish
  navig audio debleed host.wav guest.wav                 silence each mic while the other talks
  navig audio highlights episode.mp3 -n 5                five captioned vertical clips
  navig audio ad-slot episode.wav --ad read.wav          sponsor read at natural pauses
  navig audio sting "warm lo-fi, upright bass" --allow-cloud   an exact 8-second intro sting

Breath/click passes and room-tone fill are options of ``navig audio podcast-edit``.
Mounted on ``audio_app`` from ``audio.py``.
"""

from __future__ import annotations

import json as _json
from pathlib import Path
from typing import Optional

import typer

from navig_audio._typed_path import resolve_user_path
from navig_audio.commands.audio import audio_app
from navig_sdk import console as ch


def _src(p: Path) -> Path:
    src = resolve_user_path(p)
    if not src.is_file():
        ch.error(f"No such file: {src}", "A relative path resolves against the directory you typed it in.")
        raise typer.Exit(2)
    return src


def _out(out: Optional[Path]) -> Optional[Path]:
    return resolve_user_path(out) if out else None


def _fail(title: str, exc: Exception, *, usage_words: tuple[str, ...] = ("allow cloud", "consent", "say which")) -> None:
    ch.error(title, str(exc))
    raise typer.Exit(2 if any(w in str(exc) for w in usage_words) else 1)


@audio_app.command("chapters")
def audio_chapters(
    file: Path = typer.Argument(..., help="The episode (left untouched)."),
    min_minutes: float = typer.Option(2.0, "--min-minutes", help="Shortest chapter, in minutes."),
    no_ai: bool = typer.Option(False, "--no-ai", help="Place chapters at pauses only; no AI titles or notes."),
    model: str = typer.Option("small", "--model", help="Local Whisper model."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """📑 Chapters and show notes from the episode's own words."""
    from navig_audio.lab.chapters import chapters
    from navig_audio.lab.common import LabError, mmss

    try:
        res = chapters(_src(file), out_dir=_out(out), min_chapter_s=min_minutes * 60, use_ai=not no_ai, model=model)
    except LabError as exc:
        _fail("Chapters failed", exc)
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    table = ch.create_table(columns=[{"name": "at", "no_wrap": True, "justify": "right"}, {"name": "chapter"}])
    for c in res.chapters:
        table.add_row(mmss(c.start), c.title)
    ch.print_table(table)
    if res.by == "pauses":
        ch.warning("No AI answered: chapters sit at the longest pauses and are titled with their opening words.")
    ch.success(f"Saved {res.files['audio']} (chapters embedded)")
    ch.dim(f"show notes: {res.files['notes']} · json: {res.files['chapters']}")


@audio_app.command("level-speakers")
def audio_level_speakers(
    file: Path = typer.Argument(..., help="The episode (left untouched)."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Find speakers with ElevenLabs Scribe (uploads; accurate)."),
    speakers: Optional[int] = typer.Option(None, "--speakers", min=1, max=10, help="How many speakers, if you know."),
    target: Optional[float] = typer.Option(None, "--target", help="Bring everyone to this LUFS (default: the median speaker)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🎙 Bring every speaker to the same loudness."""
    from navig_audio.lab.common import LabError
    from navig_audio.lab.speakers import level_speakers

    try:
        res = level_speakers(_src(file), allow_cloud=allow_cloud, num_speakers=speakers, target_lufs=target, out_dir=_out(out))
    except LabError as exc:
        _fail("Levelling failed", exc)
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    table = ch.create_table(columns=[{"name": "speaker", "no_wrap": True}, {"name": "talks", "no_wrap": True, "justify": "right"},
                                     {"name": "before", "no_wrap": True, "justify": "right"},
                                     {"name": "gain", "no_wrap": True, "justify": "right"},
                                     {"name": "after", "no_wrap": True, "justify": "right"}])
    for s in res.speakers:
        table.add_row(s.speaker, f"{s.talk_s:.0f} s", f"{s.lufs_before:.1f}", f"{s.gain_db:+.1f} dB",
                      f"{s.lufs_after:.1f}" if s.lufs_after is not None else "—")
    ch.print_table(table)
    if res.method.startswith("local"):
        ch.warning("Speakers were told apart locally (approximate). --allow-cloud uses ElevenLabs Scribe.")
    ch.success(f"Saved {res.output} — target {res.target_lufs:.1f} LUFS")


@audio_app.command("fix-word")
def audio_fix_word(
    file: Path = typer.Argument(..., help="The recording (left untouched)."),
    say: str = typer.Option(..., "--say", help="What the speaker should have said."),
    word: Optional[str] = typer.Option(None, "--word", help="The wrong word, as transcribed."),
    at: Optional[float] = typer.Option(None, "--at", help="…or the time of the wrong word, in seconds."),
    voice: Optional[str] = typer.Option(None, "--voice", help="Use this ElevenLabs voice id instead of cloning."),
    own_voice: bool = typer.Option(False, "--own-voice", help="Confirm the speaker consents to cloning their voice."),
    keep_voice: bool = typer.Option(False, "--keep-voice", help="Keep the cloned voice in your ElevenLabs account."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Uses ElevenLabs (billed; uploads voice samples)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🩹 Re-record one word in the speaker's own voice."""
    from navig_audio.lab.common import LabError
    from navig_audio.lab.fixword import fix_word

    try:
        res = fix_word(_src(file), say, at=at, word=word, voice_id=voice, own_voice=own_voice, allow_cloud=allow_cloud,
                       out_dir=_out(out), keep_voice=keep_voice)
    except LabError as exc:
        _fail("Fix failed", exc)
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    ch.success(f"Saved {res.output}")
    ch.dim(f"“{res.replaced}” → “{res.said}” at {res.start:.2f}–{res.end:.2f} s · level {res.level_match_db:+.1f} dB · "
           f"{'cloned voice' if res.cloned else 'voice ' + res.voice} · the span is marked AI-generated")


@audio_app.command("qa")
def audio_qa(
    file: Path = typer.Argument(..., help="The episode to check."),
    target: str = typer.Option("podcast", "--target", "-t", help="Delivery target (see navig audio delivery)."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """✅ One pass/fail page before you publish."""
    from navig_audio.lab.common import LabError
    from navig_audio.lab.delivery import DeliveryError
    from navig_audio.lab.qa import run

    try:
        rep = run(_src(file), target=target)
    except (LabError, DeliveryError) as exc:
        _fail("QA failed to run", exc, usage_words=("unknown target",))
    if as_json:
        ch.raw_print(_json.dumps(rep.to_dict(), indent=2, ensure_ascii=False))
        raise typer.Exit(1 if rep.verdict == "fail" else 0)
    mark = {"pass": "[green]● pass[/green]", "warn": "[yellow]▲ warn[/yellow]", "fail": "[red]✗ fail[/red]"}
    table = ch.create_table(columns=[{"name": "check", "no_wrap": True}, {"name": "", "no_wrap": True},
                                     {"name": "measured", "no_wrap": True}, {"name": "what to do"}])
    for c in rep.checks:
        table.add_row(c.label, mark[c.status], c.value, c.detail)
    ch.print_table(table)
    {"pass": ch.success, "warn": ch.warning, "fail": ch.error}[rep.verdict](f"Overall: {rep.verdict}")
    if rep.verdict == "fail":
        raise typer.Exit(1)


@audio_app.command("debleed")
def audio_debleed(
    tracks: list[Path] = typer.Argument(..., help="Two or more mic tracks recorded at the same time."),
    depth: float = typer.Option(18.0, "--depth", min=3, max=60, help="How far a quiet mic is turned down (dB)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🎚 Silence each mic while someone else is talking."""
    from navig_audio.lab.common import LabError
    from navig_audio.lab.debleed import debleed

    try:
        res = debleed([_src(t) for t in tracks], depth_db=depth, out_dir=_out(out))
    except LabError as exc:
        _fail("Debleed failed", exc, usage_words=("at least two",))
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    table = ch.create_table(columns=[{"name": "track", "no_wrap": True}, {"name": "open", "no_wrap": True, "justify": "right"},
                                     {"name": "turned down by", "no_wrap": True, "justify": "right"}, {"name": "saved"}])
    for t in res.tracks:
        table.add_row(Path(t.source).name, f"{t.open_pct:.0f}%", f"{t.bleed_reduction_db:.0f} dB", t.output)
    ch.print_table(table)
    ch.success(f"Mix: {res.mix}")


@audio_app.command("highlights")
def audio_highlights(
    file: Path = typer.Argument(..., help="An episode — audio or video."),
    count: int = typer.Option(5, "--count", "-n", min=1, max=20),
    min_s: float = typer.Option(30.0, "--min", help="Shortest clip (s)."),
    max_s: float = typer.Option(60.0, "--max", help="Longest clip (s)."),
    title: Optional[str] = typer.Option(None, "--title", help="Title on audiogram clips."),
    list_only: bool = typer.Option(False, "--list", help="Show the picks; render nothing."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """✨ The strongest moments as captioned vertical clips."""
    from navig_audio.lab.common import LabError
    from navig_audio.lab.highlights import highlights, summary_line

    try:
        res = highlights(_src(file), count=count, min_s=min_s, max_s=max_s, out_dir=_out(out), title=title,
                         render_clips=not list_only)
    except LabError as exc:
        _fail("Highlights failed", exc)
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    table = ch.create_table(columns=[{"name": "#", "no_wrap": True, "justify": "right"}, {"name": "when · score · why", "no_wrap": True},
                                     {"name": "opens with"}])
    for k, h in enumerate(res.clips, 1):
        table.add_row(str(k), summary_line(h), h.text[:90])
    ch.print_table(table)
    if res.folder:
        ch.success(f"Saved {len(res.clips)} clips in {res.folder}")


@audio_app.command("ad-slot")
def audio_ad_slot(
    file: Path = typer.Argument(..., help="The episode (left untouched)."),
    ad: Optional[Path] = typer.Option(None, "--ad", help="The ad read to insert (omit to just list slots)."),
    at: list[float] = typer.Option([], "--at", help="Aim for this time (s; repeatable). Default: 25/50/75 %."),
    count: int = typer.Option(3, "--count", "-n", min=1, max=10),
    bed: Optional[Path] = typer.Option(None, "--bed", help="Music bed under the read (ducks under the voice)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """💰 Find natural pauses for a sponsor read and drop it in, level-matched."""
    from navig_audio.lab.adslot import describe, find_slots, insert_ads
    from navig_audio.lab.common import LabError, words

    src = _src(file)
    try:
        if ad is None:
            from navig_audio.enhance.analysis import probe

            ws = words(src)[0]
            slots = find_slots(ws, float(probe(src)["duration_s"]), at=at or None, count=count)
            if as_json:
                ch.raw_print(_json.dumps({"slots": [s.__dict__ for s in slots]}, indent=2, ensure_ascii=False))
                return
            for line in describe(slots) or ["No natural pause after a sentence — pass --at times."]:
                ch.info(line)
            ch.info(f"Next: navig audio ad-slot \"{file}\" --ad read.wav")
            return
        res = insert_ads(src, _src(ad), at=at or None, count=count, bed=_src(bed) if bed else None, out_dir=_out(out))
    except LabError as exc:
        _fail("Ad slot failed", exc)
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    for line in describe(res.slots):
        ch.info(line)
    ch.success(f"Saved {res.output} — {len(res.slots)} read(s) of {res.ad_seconds:.1f} s, chapters marked")


@audio_app.command("sting")
def audio_sting(
    description: str = typer.Argument(..., help="The show's sound, in words: genre, mood, an instrument or two."),
    seconds: float = typer.Option(8.0, "--seconds", "-s", min=2, max=30),
    name: str = typer.Option("sting", "--name", help="File name stem."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show the music plan; compose nothing."),
    allow_cloud: bool = typer.Option(False, "--allow-cloud", help="Composing is billed by ElevenLabs."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🔔 An intro sting at an exact length."""
    from navig_audio.lab.common import LabError
    from navig_audio.lab.sting import sting

    try:
        res = sting(description, seconds=seconds, allow_cloud=allow_cloud, out_dir=_out(out) or Path.cwd(), name=name,
                    dry_run=dry_run)
    except LabError as exc:
        _fail("Sting failed", exc)
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    for sec in res.plan["sections"]:
        ch.info(f"{sec['section_name']}: {sec['duration_ms'] / 1000:.1f} s — {', '.join(sec['positive_local_styles'])}")
    if dry_run:
        ch.info("Next: the same command with --allow-cloud")
        return
    ch.success(f"Saved {res.output} ({res.measured_s:.3f} s)")
