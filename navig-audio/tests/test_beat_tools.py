"""Beatmaker tools: MIDI, drums (detect/replace/tap), comp, vocal-fit, chop, doubles, mix check,
radio-vocal chain, arrange, scratch vocals. Synthetic fixtures; fake providers; no network."""

from __future__ import annotations

import io
import json
import shutil
import wave
import zipfile
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
SR = 44100


def _wav(path: Path, x: np.ndarray, sr: int = SR) -> Path:
    x = np.atleast_2d(x)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(x.shape[0])
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").T.copy().tobytes())
    return path


def _bytes(x: np.ndarray, sr: int = SR) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


def _drum_loop(bpm: float = 100.0, bars: int = 4, *, pattern: str = "basic") -> np.ndarray:
    from navig_audio.lab.drums import synth

    beat = 60.0 / bpm
    n = int(bars * 4 * beat * SR) + SR
    out = np.zeros(n)
    k, s, h = synth("kick", SR), synth("snare", SR), synth("hat", SR) * 0.5
    for bar in range(bars):
        for b in range(4):
            t = (bar * 4 + b) * beat
            a = int(t * SR)
            out[a:a + len(h)] += h
            if b in (0, 2) or (pattern == "alt" and bar % 2 and b == 3):
                out[a:a + len(k)] += k
            if b in (1, 3):
                out[a:a + len(s)] += s
    return out / np.abs(out).max() * 0.8


def _chord_track(root_hz: float, minor: bool, bpm: float = 100.0, bars: int = 8, with_drums: bool = True) -> np.ndarray:
    beat = 60.0 / bpm
    n = int(bars * 4 * beat * SR)
    t = np.arange(n) / SR
    third = 2 ** ((3 if minor else 4) / 12)
    tone = sum(np.sin(2 * np.pi * root_hz * m * t) / (k + 1) for k, m in enumerate([1, third, 1.5, 2, 2 * third]))
    tone += 0.6 * np.sin(2 * np.pi * root_hz / 2 * t)  # bass on the root
    x = 0.15 * tone / np.abs(tone).max()
    if with_drums:
        d = _drum_loop(bpm, bars)[:n]
        x[: len(d)] += 0.5 * d
    return x / np.abs(x).max() * 0.8


def _voice(f0: float, dur: float, amp: float = 0.3) -> np.ndarray:
    t = np.arange(int(dur * SR)) / SR
    ph = 2 * np.pi * np.cumsum(f0 * (1 + 0.005 * np.sin(2 * np.pi * 5 * t))) / SR
    v = sum((1 / k) * np.sin(k * ph) * np.exp(-0.5 * ((k * f0 - 800) / 900) ** 2) for k in range(1, 25))
    return amp * v / np.abs(v).max()


# ── MIDI ─────────────────────────────────────────────────────────────


def test_midi_round_trip_keeps_times_and_pitches():
    from navig_audio.lab.midi import PPQ, Note, read_notes, to_bytes

    data = to_bytes([Note(0.0, 0.25, 36, 100), Note(0.5, 0.25, 38, 90), Note(1.0, 0.1, 42, 60)], bpm=120)
    got = read_notes(data)
    assert [(p, v) for _t, p, v in got] == [(36, 100), (38, 90), (42, 60)]
    assert [t for t, _p, _v in got] == [0, PPQ, 2 * PPQ]  # 0.5 s at 120 BPM = one beat
    with pytest.raises(ValueError):
        to_bytes([Note(0, 1, 200)], bpm=120)


# ── drums ────────────────────────────────────────────────────────────


def test_hits_are_found_and_classed():
    from navig_audio.lab.drums import detect_hits, estimate_bpm

    x = _drum_loop(100, 4)
    hits = detect_hits(x, SR)
    kinds = [h.kind for h in hits]
    assert kinds.count("kick") >= 7 and kinds.count("snare") >= 7
    assert abs(estimate_bpm([h.t for h in hits]) - 100) <= 1.0


def test_drum_replace_puts_new_kicks_on_the_same_times(tmp_path):
    from navig_audio.lab.common import load
    from navig_audio.lab.drums import detect_hits, replace
    from navig_audio.lab.midi import read_notes

    src = _wav(tmp_path / "loop.wav", _drum_loop(100, 2))
    t = np.arange(int(0.3 * SR)) / SR
    boom = _wav(tmp_path / "boom.wav", 0.9 * np.sin(2 * np.pi * 50 * t) * np.exp(-t * 9))
    res = replace(src, kick=boom, blend=0.0, out_dir=tmp_path / "o")
    y, _ = load(res.output)
    orig_kicks = [h.t for h in detect_hits(_drum_loop(100, 2), SR) if h.kind == "kick"]
    new_kicks = [h.t for h in detect_hits(y[0], SR)]
    assert all(any(abs(a - b) < 0.03 for b in new_kicks) for a in orig_kicks)
    assert len(read_notes(Path(res.midi).read_bytes())) == len(res.hits)
    with pytest.raises(Exception, match="at least one"):
        replace(src)


def test_tap_beat_reads_the_tempo_and_writes_a_pattern(tmp_path):
    from navig_audio.lab.drums import synth, tap_beat

    rng = np.random.default_rng(1)
    beat = 60.0 / 92
    x = np.zeros(int(6 * SR))
    for i in range(16):
        t = i * beat / 2 + rng.normal(0, 0.006)
        kind = "kick" if i % 4 == 0 else "hat" if i % 2 else "snare"
        s = synth(kind, SR)
        a = int(t * SR)
        x[a:a + len(s)] += s[: len(x) - a]
    res = tap_beat(_wav(tmp_path / "taps.wav", x * 0.6), bars=2, out_dir=tmp_path)
    assert abs(res.bpm - 92) <= 2 or abs(res.bpm / 2 - 92) <= 2
    assert res.counts["kick"] >= 2 and Path(res.midi).exists() and Path(res.output).exists()


# ── comp ─────────────────────────────────────────────────────────────


def test_comp_picks_the_clean_take_per_phrase(tmp_path):
    from navig_audio.lab.comp import comp

    rng = np.random.default_rng(2)
    gap = np.zeros(int(0.5 * SR))
    phr = [_voice(150, 1.2), _voice(170, 1.2), _voice(160, 1.2)]
    clean = np.concatenate([gap, phr[0], gap, phr[1], gap, phr[2], gap])
    a = clean + rng.normal(0, 0.002, len(clean))
    b = clean + rng.normal(0, 0.002, len(clean))
    n1 = slice(int(0.5 * SR), int(1.7 * SR))
    a[n1] += rng.normal(0, 0.08, n1.stop - n1.start)  # take A: noisy first phrase
    n3 = slice(int(4.1 * SR), int(5.3 * SR))
    b[n3] = np.clip(b[n3] * 6, -1, 1)  # take B: clipped last phrase
    res = comp([_wav(tmp_path / "a.wav", a), _wav(tmp_path / "b.wav", b)], bpm=90, out_dir=tmp_path / "o")
    assert len(res.phrases) == 3
    assert res.phrases[0].chosen == 1 and res.phrases[2].chosen == 0, [p.scores for p in res.phrases]
    assert Path(res.output).exists()


def test_comp_aligns_a_late_take(tmp_path):
    from navig_audio.lab.comp import comp

    v = np.concatenate([np.zeros(SR // 2), _voice(150, 1.0), np.zeros(SR // 2), _voice(170, 1.0), np.zeros(SR // 2)])
    late = np.concatenate([np.zeros(int(0.12 * SR)), v])[: len(v)]
    res = comp([_wav(tmp_path / "a.wav", v), _wav(tmp_path / "b.wav", late)], out_dir=tmp_path)
    assert abs(res.offsets_s[1] + 0.12) < 0.02


# ── vocal fit ────────────────────────────────────────────────────────


def test_key_shift_maths():
    from navig_audio.lab.vocalfit import fold_ratio, key_shift

    assert key_shift("C", "major", "D", "major") == 2
    assert key_shift("C", "major", "A", "minor") == 0  # relative keys share their notes
    assert key_shift("A", "minor", "F#", "minor") == -3
    assert abs(fold_ratio(200 / 100) - 1.0) < 1e-9 and abs(fold_ratio(98 / 100) - 0.98) < 1e-9


def test_vocal_fit_reports_and_fixes_a_key_gap(tmp_path):
    from navig_audio.lab.vocalfit import fit

    beat = _wav(tmp_path / "beat.wav", _chord_track(220.0, True))  # A minor
    vocal = _wav(tmp_path / "vox.wav", _chord_track(220.0 * 2 ** (2 / 12), True, with_drums=True))  # B minor
    rep = fit(vocal, beat, fix="beat", out_dir=tmp_path / "o", vocal_bpm=100, beat_bpm=100)
    assert rep.beat_key.startswith("A") and rep.vocal_key.startswith("B")
    assert rep.semitones == 2 and rep.output and Path(rep.output).exists()


# ── chop ─────────────────────────────────────────────────────────────


def test_chop_slices_bars_and_finds_the_loop(tmp_path):
    from navig_audio.lab.chop import chop
    from navig_audio.lab.midi import read_notes

    src = _wav(tmp_path / "rec.wav", _chord_track(220.0, False, bars=8))
    res = chop(src, out_dir=tmp_path, bpm=100)
    assert res.bars >= 7 and len(res.slices) == res.bars
    assert res.loop_bars in (1, 2, 4) and res.loop_similarity > 0.9
    notes = read_notes(Path(res.midi).read_bytes())
    assert [p for _t, p, _v in notes] == [36 + i for i in range(res.bars)]
    assert (Path(res.folder) / "loop.wav").exists()


# ── doubles ──────────────────────────────────────────────────────────


def test_doubles_stay_solid_in_mono(tmp_path):
    from navig_audio.lab.common import load
    from navig_audio.lab.doubles import doubles

    res = doubles(_wav(tmp_path / "lead.wav", _voice(180, 3.0)), voices=2, out_dir=tmp_path)
    y, _ = load(res.output)
    assert y.shape[0] == 2 and res.ripple_db <= 1.5 + 1e-6, res.to_dict()
    assert {np.sign(v["pan"]) for v in res.voices} == {-1.0, 1.0}
    with pytest.raises(Exception, match="harmony is"):
        doubles(_wav(tmp_path / "l2.wav", _voice(180, 1.0)), harmony="ninth")


# ── mix check ────────────────────────────────────────────────────────


def test_mix_check_flags_wide_bass_and_mono_bass_fixes_it(tmp_path):
    from navig_audio.lab.mixcheck import check, measure, mono_bass

    t = np.arange(int(4 * SR)) / SR
    bass = 0.4 * np.sin(2 * np.pi * 55 * t)
    quad = 0.4 * np.cos(2 * np.pi * 55 * t)  # 90° apart: a wide, decorrelated low end
    hi = 0.1 * np.random.default_rng(3).normal(0, 1, len(t))
    ref = np.vstack([bass + hi, bass + hi * 0.9])
    src = _wav(tmp_path / "mix.wav", np.vstack([bass + hi, quad + hi]))
    res = check(src, _wav(tmp_path / "ref.wav", ref))
    assert res.mix.low_correlation < 0.6 and any("fold it to mono" in f for f in res.fixes)
    fixed = mono_bass(src, out_dir=tmp_path / "o")
    assert measure(fixed).low_correlation > 0.9
    anti = check(_wav(tmp_path / "anti.wav", np.vstack([bass + hi, -bass + hi])), tmp_path / "ref.wav")
    assert any("out of phase" in f for f in anti.fixes)  # folding would delete it: say so instead


# ── radio vocal chain ────────────────────────────────────────────────


def test_radio_vocal_preset_plans_the_vocal_stages(tmp_path):
    from navig_audio.enhance import analyze, plan
    from navig_audio.enhance import presets as presets_mod

    pr = presets_mod.load("audio-enhance/radio-vocal")
    rep = analyze(_wav(tmp_path / "v.wav", np.concatenate([_voice(140, 2.0), np.zeros(SR // 2), _voice(160, 2.0)])),
                  category="speech")
    names = [s.name for s in plan(rep, "studio", pr).stages]
    assert {"deplosive", "deess", "breath", "compress", "band"} <= set(names) and "eq" not in names
    assert names.index("deess") < names.index("compress") < names.index("breath")


# ── arrange ──────────────────────────────────────────────────────────


def test_arrange_builds_bar_aligned_sections(tmp_path):
    from navig_audio.enhance.analysis import probe
    from navig_audio.lab.arrange import arrange

    src = _wav(tmp_path / "beat.wav", _chord_track(220.0, True, bars=8))
    res = arrange(src, bars=4, out_dir=tmp_path, bpm=100)
    bar = 4 * 60 / 100
    assert abs(res.bar_s - bar) < 1e-6 and res.method == "band-split"
    assert abs(probe(Path(res.files["arrangement"]))["duration_s"] - 5 * 4 * bar) < 0.05
    assert {"intro", "breakdown", "drop"} <= set(res.files)


# ── scratch vocals ───────────────────────────────────────────────────


def test_lyrics_become_a_demo_sheet(tmp_path):
    from navig_audio.lab.scratch import demo_sheet, read_lyrics

    f = tmp_path / "hook.txt"
    f.write_text("# hook\nWe run it on a box at home\n\n[chorus]\nQuiet fans and mirrored drives\n", encoding="utf-8")
    lines = read_lyrics(f)
    sheet, voices = demo_sheet(lines, start_bar=3)
    assert [ln["text"] for ln in sheet["lines"]] == lines and sheet["start_bar"] == 3
    assert voices["voices"]["mc"]["voice_id"]


class _FakeSing:
    def __init__(self):
        self.plans, self.splits = [], 0

    async def compose(self, plan):
        self.plans.append(plan)
        return _bytes(_voice(200, 10.0))

    async def stems(self, src, *, six):
        self.splits += 1
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("song/vocals.wav", _bytes(_voice(200, 6.0)))
            z.writestr("song/instrumental.wav", _bytes(np.zeros(SR)))
        return buf.getvalue()


def test_sung_guide_needs_consent_and_lands_on_the_bar(tmp_path):
    from navig_audio.lab.common import LabError
    from navig_audio.lab.scratch import sing

    beat = _wav(tmp_path / "beat.wav", _chord_track(220.0, True, bars=8))
    dry = sing(beat, ["line one", "line two"], dry_run=True, bpm=100)
    assert dry.bpm == pytest.approx(100, abs=1) and dry.plan["sections"][0]["lines"]
    with pytest.raises(LabError, match="allow cloud"):
        sing(beat, ["line one"], bpm=100)
    fake = _FakeSing()
    res = sing(beat, ["line one", "line two"], allow_cloud=True, provider=fake, out_dir=tmp_path / "o", bpm=100, start_bar=2)
    assert len(fake.plans) == 1 and fake.splits == 1 and Path(res.output).exists()
    assert json.loads(Path(res.output + ".json").read_text(encoding="utf-8"))["tag"] == "GUIDE — NOT FOR RELEASE"
