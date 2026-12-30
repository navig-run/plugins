"""Beatmaker tools — comp, vocal-fit, chop, doubles, drum-replace, tap-beat, arrange.

  navig audio comp take1.wav take2.wav take3.wav --beat beat.wav   best phrase of every take, joined
  navig audio vocal-fit vocal.wav --beat beat.wav [--fix beat]      tempo + key gap, and the move that closes it
  navig audio chop record.wav                                       bar slices + the loop + a MIDI map
  navig audio doubles lead.wav --voices 2 [--harmony third]         doubles that stay solid in mono
  navig audio drum-replace loop.wav --kick k.wav --snare s.wav      your hits at the same timing
  navig audio tap-beat taps.wav --bars 4                            tapped rhythm → a drum pattern + MIDI
  navig audio arrange beat.wav [--stems song.stems]                 intro / breakdown / drop, same key + tempo

The radio-ready vocal chain is ``navig audio enhance vocal.wav --preset audio-enhance/radio-vocal``;
the mix-vs-reference check is ``navig audio match mix.wav --ref ref.wav --check``; scratch vocals
from lyrics are ``navig audio beat demo beat.wav --lyrics hook.txt`` (``--sing`` for a sung guide).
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


def _fail(title: str, exc: Exception, usage: tuple[str, ...] = ()) -> None:
    ch.error(title, str(exc))
    raise typer.Exit(2 if any(w in str(exc) for w in usage) else 1)


@audio_app.command("comp")
def audio_comp(
    takes: list[Path] = typer.Argument(..., help="Two or more takes of the same part."),
    beat: Optional[Path] = typer.Option(None, "--beat", help="The beat they were recorded to (timing is judged on its grid)."),
    bpm: Optional[float] = typer.Option(None, "--bpm", help="…or just its tempo."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🎯 Score every take phrase by phrase and join the best into one comp."""
    from navig_audio.lab.common import LabError
    from navig_audio.lab.comp import comp

    try:
        res = comp([_src(t) for t in takes], beat=_src(beat) if beat else None, bpm=bpm, out_dir=_out(out))
    except LabError as exc:
        _fail("Comp failed", exc, ("at least two",))
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    names = [Path(t).name for t in res.takes]
    table = ch.create_table(columns=[{"name": "phrase", "no_wrap": True}, *[{"name": n, "no_wrap": True, "justify": "right"} for n in names],
                                     {"name": "used", "no_wrap": True}])
    for p in res.phrases:
        cells = [f"[bold]{s['total']:.2f}[/bold]" if i == p.chosen else f"{s['total']:.2f}" for i, s in enumerate(p.scores)]
        table.add_row(f"{p.start:.1f}–{p.end:.1f}s", *cells, names[p.chosen])
    ch.print_table(table)
    ch.success(f"Saved {res.output}")
    ch.dim("phrases won: " + ", ".join(f"{k} {v}" for k, v in res.wins.items()))


@audio_app.command("vocal-fit")
def audio_vocal_fit(
    vocal: Path = typer.Argument(..., help="The vocal (acapella)."),
    beat: Path = typer.Option(..., "--beat", help="The beat it should sit on."),
    fix: Optional[str] = typer.Option(None, "--fix", help="Write a moved copy: beat · vocal"),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🎼 Is the vocal in the beat's tempo and key? How far off, and the move that fixes it."""
    from navig_audio.lab.common import LabError
    from navig_audio.lab.vocalfit import fit

    try:
        rep = fit(_src(vocal), _src(beat), fix=fix, out_dir=_out(out))
    except LabError as exc:
        _fail("Fit failed", exc, ("fix is",))
    if as_json:
        ch.raw_print(_json.dumps(rep.to_dict(), indent=2, ensure_ascii=False))
        return
    table = ch.create_table(columns=[{"name": "", "no_wrap": True}, {"name": "vocal", "no_wrap": True},
                                     {"name": "beat", "no_wrap": True}, {"name": "gap"}])
    table.add_row("tempo", f"{rep.vocal_bpm:g} BPM", f"{rep.beat_bpm:g} BPM",
                  "in time" if abs(rep.tempo_ratio - 1) <= 0.02 else f"vocal runs at {rep.tempo_ratio * 100:.1f}% of the beat")
    table.add_row("key", rep.vocal_key, rep.beat_key,
                  "same key" if rep.semitones == 0 else f"move the beat {rep.semitones:+d} semitone(s)")
    ch.print_table(table)
    if rep.key_confidence < 0.5:
        ch.warning(f"Key confidence is low ({rep.key_confidence:.2f}) — rapped vocals carry little pitch.")
    if rep.output:
        ch.success(f"Saved {rep.output}")
    elif rep.verdict != "in-key-and-tempo":
        ch.info(f"Next: navig audio vocal-fit \"{vocal}\" --beat \"{beat}\" --fix beat")


@audio_app.command("chop")
def audio_chop(
    record: Path = typer.Argument(..., help="The record or beat to chop."),
    bpm: Optional[float] = typer.Option(None, "--bpm", help="Tempo hint, if the detector is off."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🔪 Bar slices, the loop that repeats, and a MIDI map for a sampler."""
    from navig_audio.lab.chop import chop
    from navig_audio.lab.common import LabError

    try:
        res = chop(_src(record), out_dir=_out(out), bpm=bpm)
    except LabError as exc:
        _fail("Chop failed", exc)
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    ch.success(f"{res.bars} bar slices at {res.bpm:g} BPM in {res.folder}")
    ch.dim(f"loop: {res.loop_bars} bar(s) from bar {res.loop_start_bar} (repeat match {res.loop_similarity:.2f}) · "
           f"MIDI map: {Path(res.midi).name} (slice n = note {36}+n)")
    for n in res.notes:
        ch.warning(n)


@audio_app.command("doubles")
def audio_doubles(
    lead: Path = typer.Argument(..., help="The lead vocal."),
    voices: int = typer.Option(2, "--voices", "-n", min=1, max=6),
    harmony: Optional[str] = typer.Option(None, "--harmony", help="third · fourth · fifth · octave · octave-down"),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """👥 Stack doubles (and a harmony) that stay solid in mono."""
    from navig_audio.lab.common import LabError
    from navig_audio.lab.doubles import doubles

    try:
        res = doubles(_src(lead), voices=voices, harmony=harmony, out_dir=_out(out))
    except LabError as exc:
        _fail("Doubles failed", exc, ("harmony is", "1–6"))
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    for v in res.voices:
        ch.dim(f"double: {v['cents']:+.1f} cents · {v['delay_ms']:.0f} ms · pan {v['pan']:+.2f}")
    ch.success(f"Saved {res.output} (mono comb ripple {res.ripple_db:.1f} dB) · doubles alone: {res.doubles_only}")
    for n in res.notes:
        ch.info(n)


@audio_app.command("drum-replace")
def audio_drum_replace(
    loop: Path = typer.Argument(..., help="A drum loop (split a full mix first with navig audio stems)."),
    kick: Optional[Path] = typer.Option(None, "--kick"),
    snare: Optional[Path] = typer.Option(None, "--snare"),
    hat: Optional[Path] = typer.Option(None, "--hat"),
    blend: float = typer.Option(0.0, "--blend", min=0.0, max=1.0, help="How much of the original to keep (0–1)."),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🥁 Detect kicks, snares and hats and swap in your own samples at the same timing."""
    from navig_audio.lab.common import LabError
    from navig_audio.lab.drums import replace

    try:
        res = replace(_src(loop), kick=_src(kick) if kick else None, snare=_src(snare) if snare else None,
                      hat=_src(hat) if hat else None, blend=blend, out_dir=_out(out))
    except LabError as exc:
        _fail("Drum replace failed", exc, ("give at least one", "blend is"))
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    ch.success(f"Saved {res.output} · MIDI {res.midi}")
    ch.dim(", ".join(f"{v} {k}s" for k, v in res.counts.items()) + (f" · {res.bpm:g} BPM" if res.bpm else ""))


@audio_app.command("tap-beat")
def audio_tap_beat(
    taps: Path = typer.Argument(..., help="A recording of you tapping or beatboxing the rhythm."),
    bars: int = typer.Option(4, "--bars", min=1, max=64),
    bpm: Optional[float] = typer.Option(None, "--bpm", help="Force the tempo instead of reading it from the taps."),
    swing: float = typer.Option(0.0, "--swing", min=0.0, max=1.0),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """👏 Tap a rhythm, get a drum pattern at that tempo (audio + MIDI)."""
    from navig_audio.lab.common import LabError
    from navig_audio.lab.drums import tap_beat

    try:
        res = tap_beat(_src(taps), bars=bars, bpm=bpm, out_dir=_out(out), swing=swing)
    except LabError as exc:
        _fail("Tap beat failed", exc, ("tap at least",))
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    ch.success(f"Saved {res.output} at {res.bpm:g} BPM · MIDI {res.midi}")
    ch.dim(", ".join(f"{v} {k}s" for k, v in res.counts.items()))


@audio_app.command("arrange")
def audio_arrange(
    beat: Path = typer.Argument(..., help="The beat (a loop or a full track)."),
    stems: Optional[Path] = typer.Option(None, "--stems", help="Its split stems folder — makes 'drums out' exact."),
    bars: int = typer.Option(8, "--bars", min=2, max=32, help="Bars per section."),
    bpm: Optional[float] = typer.Option(None, "--bpm"),
    out: Optional[Path] = typer.Option(None, "--out", "-o"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """🧱 Intro, breakdown and drop versions of a beat — same key and tempo."""
    from navig_audio.lab.arrange import arrange
    from navig_audio.lab.common import LabError

    try:
        res = arrange(_src(beat), stems=resolve_user_path(stems) if stems else None, bars=bars, out_dir=_out(out), bpm=bpm)
    except LabError as exc:
        _fail("Arrange failed", exc)
    if as_json:
        ch.raw_print(_json.dumps(res.to_dict(), indent=2, ensure_ascii=False))
        return
    for s in res.sections:
        ch.dim(f"{s['start_s']:>6.1f}s  {s['section']}")
    ch.success(f"Saved {res.files['arrangement']} ({res.bpm:g} BPM, drums out via {res.method})")
