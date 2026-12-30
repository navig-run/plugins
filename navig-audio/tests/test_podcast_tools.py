"""Podcaster tools: chapters, level-speakers, fix-word, qa, debleed, breaths/clicks, room tone,
highlights, ad-slot, sting. Synthetic fixtures only; fake providers; no network."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import wave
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


def _wav_bytes(x: np.ndarray, sr: int = SR) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


def _voice(f0: float, dur: float, formant: float = 700.0, amp: float = 0.2, seed: int = 0) -> np.ndarray:
    t = np.arange(int(dur * SR)) / SR
    ph = 2 * np.pi * np.cumsum(f0 * (1 + 0.01 * np.sin(2 * np.pi * 5 * t))) / SR
    v = sum((1 / k) * np.sin(k * ph) * np.exp(-0.5 * ((k * f0 - formant) / 900) ** 2) for k in range(1, 30))
    syll = 0.55 + 0.45 * np.abs(np.sin(2 * np.pi * 2.2 * t))  # syllable-ish level movement
    return amp * v / np.abs(v).max() * syll


def _room(n: int, amp: float = 0.002, seed: int = 1) -> np.ndarray:
    return np.random.default_rng(seed).normal(0, amp, n)


def _words_for(spans: list[tuple[float, float]], text: str = "word") -> list[dict]:
    out = []
    for k, (a, b) in enumerate(spans):
        step = (b - a) / 4
        for j in range(4):
            out.append({"word": f"{text}{k}{j}" + ("." if j == 3 else ""), "start": round(a + j * step, 3),
                        "end": round(a + (j + 1) * step - 0.02, 3)})
    return out


def _dialogue(tmp_path: Path, *, quiet_db: float = -12.0) -> tuple[Path, list, list[dict]]:
    """Two alternating speakers, the second ``quiet_db`` quieter, with room tone between turns."""
    from navig_audio.lab.speakers import Turn

    parts, turns, t = [], [], 0.0
    for i in range(8):
        who = i % 2
        d = 2.0
        amp = 0.2 if who == 0 else 0.2 * 10 ** (quiet_db / 20)
        parts.append(_voice(110 if who == 0 else 220, d, 600 if who == 0 else 1500, amp))
        turns.append(Turn(f"speaker_{who}", t, t + d))
        t += d
        parts.append(np.zeros(int(0.6 * SR)))
        t += 0.6
    x = np.concatenate(parts)
    x = x + _room(len(x))
    p = _wav(tmp_path / "talk.wav", x)
    return p, turns, _words_for([(tt.start, tt.end) for tt in turns])


# ── chapters ─────────────────────────────────────────────────────────


def _probe_chapters(p: Path) -> list[dict]:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(p)], capture_output=True, text=True)
    return json.loads(out.stdout).get("chapters", [])


def test_chapters_with_ai_snap_to_sentence_starts_and_embed(tmp_path):
    from navig_audio.lab.chapters import chapters

    src, turns, ws = _dialogue(tmp_path)
    def fake_ask(prompt, system):
        assert "[0:00|" in prompt
        return json.dumps({"chapters": [{"start": 0, "title": "Opening"}, {"start": 10.9, "title": "Main topic"}],
                           "summary": "Two people talk.", "notes": ["one", "two"]})

    res = chapters(src, out_dir=tmp_path / "o", min_chapter_s=5, word_list=ws, ask=fake_ask)
    assert res.by == "ai" and [c.title for c in res.chapters] == ["Opening", "Main topic"]
    starts = {round(w["start"], 2) for w in ws}
    assert all(c.start in starts or c.start == 0 for c in res.chapters)  # snapped onto real sentence starts
    emb = _probe_chapters(Path(res.files["audio"]))
    assert [c["tags"]["title"] for c in emb] == ["Opening", "Main topic"]
    assert "Two people talk." in Path(res.files["notes"]).read_text(encoding="utf-8")


def test_chapters_fall_back_to_pauses_when_no_ai(tmp_path):
    from navig_audio.lab.chapters import chapters
    from navig_audio.lab.common import LabError

    src, _turns, ws = _dialogue(tmp_path)

    def no_ai(prompt, system):
        raise LabError("no AI configured")

    res = chapters(src, out_dir=tmp_path, min_chapter_s=5, word_list=ws, ask=no_ai)
    assert res.by == "pauses" and res.chapters[0].start == 0 and len(res.chapters) >= 2
    assert "no AI was available" in Path(res.files["notes"]).read_text(encoding="utf-8")


# ── level speakers ───────────────────────────────────────────────────


def test_level_speakers_brings_the_quiet_guest_up(tmp_path):
    from navig_audio.lab.speakers import level_speakers

    src, turns, _ws = _dialogue(tmp_path, quiet_db=-12)
    res = level_speakers(src, turns=turns, out_dir=tmp_path / "o")
    before = {s.speaker: s.lufs_before for s in res.speakers}
    after = {s.speaker: s.lufs_after for s in res.speakers}
    assert abs(before["speaker_0"] - before["speaker_1"]) > 9
    assert abs(after["speaker_0"] - after["speaker_1"]) < 1.5, res.to_dict()["speakers"]
    assert Path(res.output).name == "talk.leveled.wav" and src.exists()


def test_local_diarization_tells_two_voices_apart(tmp_path):
    from navig_audio.lab.common import load
    from navig_audio.lab.speakers import diarize_local

    src, turns, _ws = _dialogue(tmp_path, quiet_db=-3)
    x, sr = load(src, mono=True)
    got = diarize_local(x[0], sr, [(t.start, t.end) for t in turns])
    assert [g.speaker for g in got] == [t.speaker for t in turns]


def test_scribe_payload_becomes_turns():
    from navig_audio.lab.speakers import turns_from_scribe

    payload = {"words": [{"text": "hi", "type": "word", "start": 0.0, "end": 0.3, "speaker_id": "speaker_0"},
                         {"text": " ", "type": "spacing", "start": 0.3, "end": 0.35},
                         {"text": "there", "type": "word", "start": 0.35, "end": 0.7, "speaker_id": "speaker_0"},
                         {"text": "yo", "type": "word", "start": 1.0, "end": 1.2, "speaker_id": "speaker_1"}]}
    got = turns_from_scribe(payload)
    assert [(t.speaker, t.start, t.end) for t in got] == [("speaker_0", 0.0, 0.7), ("speaker_1", 1.0, 1.2)]


# ── fix word ─────────────────────────────────────────────────────────


class _FakeVoice:
    def __init__(self):
        self.cloned, self.spoken, self.deleted = [], [], []

    async def clone(self, name, samples):
        self.cloned.append((name, [Path(s).exists() for s in samples]))
        return "voice-123"

    async def delete(self, voice_id):
        self.deleted.append(voice_id)

    async def speak(self, text, voice_id, previous_text, next_text):
        self.spoken.append((text, voice_id, previous_text, next_text))
        return _wav_bytes(np.concatenate([np.zeros(2000), _voice(150, 0.5, 900, 0.5), np.zeros(2000)]))


def test_fix_word_needs_consent_then_splices_in_place(tmp_path):
    from navig_audio.lab.common import LabError, load
    from navig_audio.lab.fixword import fix_word

    src, _turns, ws = _dialogue(tmp_path)
    with pytest.raises(LabError, match="allow cloud"):
        fix_word(src, "Nikolai", word="word12", word_list=ws)
    with pytest.raises(LabError, match="consent"):
        fix_word(src, "Nikolai", word="word12", word_list=ws, allow_cloud=True)
    fake = _FakeVoice()
    res = fix_word(src, "Nikolai", word="word12", word_list=ws, allow_cloud=True, own_voice=True, provider=fake,
                   out_dir=tmp_path / "o")
    assert fake.cloned and fake.cloned[0][1] == [True]
    text, vid, prev, nxt = fake.spoken[0]
    assert (text, vid) == ("Nikolai", "voice-123") and prev.endswith("word11") and nxt.startswith("word13")
    x, sr = load(src)
    y, _ = load(res.output)
    target = next(w for w in ws if w["word"] == "word12")
    expect = x.shape[1] / sr - (target["end"] - target["start"]) + (res.end - res.start)
    assert abs(y.shape[1] / sr - expect) < 0.05
    assert json.loads(Path(res.output + ".json").read_text(encoding="utf-8"))["generated_span"] == [res.start, res.end]
    assert fake.deleted == ["voice-123"] and not res.voice_kept  # the one-off clone is removed
    assert res.clone_sample_s < x.shape[1] / sr  # only the speaker's own turns were sent


# ── QA ───────────────────────────────────────────────────────────────


def test_qa_flags_clipping_silence_and_a_cut_off_ending(tmp_path):
    from navig_audio.lab.qa import run

    v = _voice(140, 4.0, 800, 0.9)
    clipped = np.clip(v * 3, -1, 1)
    x = np.concatenate([_room(SR) , v * 0.3, _room(int(5 * SR)), clipped])  # 5 s gap, clipped, ends at full level
    rep = run(_wav(tmp_path / "ep.wav", x))
    by = {c.id: c for c in rep.checks}
    assert by["clipping"].status in ("warn", "fail")
    assert by["silence"].status == "warn" and by["silence"].at
    assert by["ending"].status == "warn"
    assert rep.verdict == "fail" or rep.verdict == "warn"


def test_qa_passes_a_clean_levelled_file(tmp_path):
    from navig_audio.lab.delivery import fix
    from navig_audio.lab.qa import run

    v = np.concatenate([np.zeros(int(0.5 * SR)), _voice(140, 6.0, 800, 0.2), np.zeros(int(0.5 * SR))])
    src = _wav(tmp_path / "ok.wav", v + _room(len(v), 0.0003))
    fixed, _chk = fix(src, "podcast", out_dir=tmp_path / "o")
    rep = run(fixed)
    by = {c.id: c.status for c in rep.checks}
    assert by["loudness"] == "pass" and by["true_peak"] == "pass" and by["clipping"] == "pass", rep.to_dict()


# ── debleed ──────────────────────────────────────────────────────────


def test_debleed_turns_down_the_other_voice(tmp_path):
    from navig_audio.lab.common import load
    from navig_audio.lab.debleed import debleed

    a_v, b_v = _voice(110, 2.0, 600, 0.3), _voice(220, 2.0, 1500, 0.3)
    gap = np.zeros(int(0.5 * SR))
    host = np.concatenate([a_v, gap, 0.3 * b_v, gap])   # host mic: host, then bleed from guest
    guest = np.concatenate([0.3 * a_v, gap, b_v, gap])  # guest mic: bleed from host, then guest
    res = debleed([_wav(tmp_path / "host.wav", host), _wav(tmp_path / "guest.wav", guest)], out_dir=tmp_path / "o")
    h, _ = load(res.tracks[0].output)
    n = len(a_v) + len(gap)

    def rms(v):
        return 20 * np.log10(np.sqrt(np.mean(v ** 2)) + 1e-12)

    assert rms(h[0, n + 4410: n + len(b_v) - 4410]) < rms(host[n + 4410: n + len(b_v) - 4410]) - 12  # bleed down
    assert abs(rms(h[0, 4410: len(a_v) - 4410]) - rms(host[4410: len(a_v) - 4410])) < 1.0  # host's own voice kept
    assert Path(res.mix).exists()


def test_debleed_needs_two_tracks(tmp_path):
    from navig_audio.lab.common import LabError
    from navig_audio.lab.debleed import debleed

    with pytest.raises(LabError, match="at least two"):
        debleed([_wav(tmp_path / "a.wav", _voice(110, 1.0))])


# ── breaths, clicks, room tone ───────────────────────────────────────


def test_breath_is_found_between_words_and_ducked_not_cut(tmp_path):
    from navig_audio.lab.common import load
    from navig_audio.lab.podcast_edit import CutList, apply_cuts, detect_breaths

    rng = np.random.default_rng(3)
    breath = np.convolve(rng.normal(0, 0.03, int(0.35 * SR)), np.ones(3) / 3, "same")  # airy noise
    breath *= np.hanning(len(breath))
    x = np.concatenate([_voice(140, 1.5, 800, 0.25), np.zeros(int(0.1 * SR)), breath, np.zeros(int(0.1 * SR)),
                        _voice(140, 1.5, 800, 0.25)])
    x = x + _room(len(x))
    src = _wav(tmp_path / "b.wav", x)
    ws = [{"word": "one.", "start": 0.0, "end": 1.5}, {"word": "two.", "start": 2.05, "end": 3.55}]
    cuts = detect_breaths(x, SR, ws)
    assert len(cuts) == 1 and 1.55 <= cuts[0].start <= 1.75 and cuts[0].action == "duck"
    dst, removed = apply_cuts(CutList(str(src), "en", 3.55, cuts), out_dir=tmp_path / "o")
    y, _ = load(dst)
    assert removed == 0.0 and abs(y.shape[1] - len(x)) < 2  # ducked, length kept
    a, b = int(cuts[0].start * SR) + 1000, int(cuts[0].end * SR) - 1000
    assert np.sqrt(np.mean(y[0, a:b] ** 2)) < 0.4 * np.sqrt(np.mean(x[a:b] ** 2))


def test_click_is_repaired_in_place(tmp_path):
    from navig_audio.lab.common import load
    from navig_audio.lab.podcast_edit import CutList, apply_cuts, detect_clicks

    x = _voice(140, 2.0, 800, 0.2)
    x[SR] += 0.8  # a mouth click
    src = _wav(tmp_path / "c.wav", x)
    cuts = detect_clicks(x, SR)
    assert any(abs(c.start - 1.0) < 0.01 for c in cuts)
    dst, _ = apply_cuts(CutList(str(src), "en", 2.0, cuts), out_dir=tmp_path)
    y, _ = load(dst)
    assert np.abs(y[0, SR - 20: SR + 20]).max() < 0.5


def test_keep_timing_fills_cuts_with_room_tone(tmp_path):
    from navig_audio.lab.common import load
    from navig_audio.lab.podcast_edit import Cut, CutList, apply_cuts

    src, _turns, _ws = _dialogue(tmp_path)
    x, sr = load(src)
    cl = CutList(str(src), "en", x.shape[1] / sr, [Cut(2.0, 2.5, "pause", "gap")])
    dst, removed = apply_cuts(cl, out_dir=tmp_path / "o", keep_timing=True)
    y, _ = load(dst)
    assert removed == 0.0 and y.shape[1] == x.shape[1]
    seg = y[0, int(2.1 * sr): int(2.4 * sr)]
    assert 0 < np.sqrt(np.mean(seg ** 2)) < 0.01  # room tone, not silence and not speech


def test_room_tone_refuses_a_gated_recording():
    from navig_audio.lab.common import LabError
    from navig_audio.lab.roomtone import extract

    x = np.concatenate([_voice(140, 1.0), np.zeros(SR), _voice(140, 1.0)])[None]
    with pytest.raises(LabError, match="room tone"):
        extract(x.astype(np.float32), SR)


# ── highlights ───────────────────────────────────────────────────────


def test_highlights_pick_non_overlapping_and_render_audiograms(tmp_path):
    from navig_audio.lab.highlights import highlights

    parts, spans, t = [], [], 0.0
    for i in range(12):
        loud = i in (3, 4, 9)
        parts.append(_voice(140, 2.5, 800, 0.35 if loud else 0.08))
        spans.append((t, t + 2.5))
        t += 2.5
        parts.append(np.zeros(int(0.6 * SR)))
        t += 0.6
    x = np.concatenate(parts) + _room(int(t * SR) + 10)[: sum(len(p) for p in parts)]
    src = _wav(tmp_path / "ep.wav", x)
    ws = _words_for(spans)
    ws[12]["word"] = "Why?"  # a hook at the start of the loud passage
    res = highlights(src, count=2, min_s=5, max_s=7, out_dir=tmp_path, word_list=ws)
    assert len(res.clips) == 2
    a, b = res.clips
    assert a.end + 5 <= b.start or b.end + 5 <= a.start
    assert any(9.0 <= c.start <= 13.0 for c in res.clips)
    for c in res.clips:
        info = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=width,height",
                               "-of", "csv=p=0", c.output], capture_output=True, text=True).stdout.strip()
        assert info == "1080,1920"


# ── ad slot ──────────────────────────────────────────────────────────


def test_ad_slots_sit_after_sentences_and_the_read_is_level_matched(tmp_path):
    from navig_audio.lab.adslot import find_slots, insert_ads
    from navig_audio.mastering.loudness import measure

    src, turns, ws = _dialogue(tmp_path)
    dur = turns[-1].end + 0.6
    slots = find_slots(ws, dur, count=2)
    assert slots and all(any(abs(s.at - (w["end"] + 0.3)) < 0.35 for w in ws if w["word"].endswith(".")) for s in slots)
    ad = _wav(tmp_path / "ad.wav", _voice(180, 3.0, 1000, 0.6))
    res = insert_ads(src, ad, count=2, out_dir=tmp_path / "o", word_list=ws)
    out = Path(res.output)
    ch = _probe_chapters(out)
    assert [c["tags"]["title"] for c in ch].count("Sponsor") == len(res.slots)
    assert abs(measure(out).lufs - measure(src).lufs) < 2.0


# ── sting ────────────────────────────────────────────────────────────


class _FakeComposer:
    def __init__(self):
        self.plans = []

    async def compose(self, plan):
        self.plans.append(plan)
        return _wav_bytes(_voice(220, 10.0, 1200, 0.4))


def test_sting_is_exactly_the_requested_length(tmp_path):
    from navig_audio.lab.common import LabError
    from navig_audio.lab.sting import sting

    dry = sting("warm lo-fi, upright bass", seconds=8, dry_run=True)
    assert sum(s["duration_ms"] for s in dry.plan["sections"]) == 10000
    with pytest.raises(LabError, match="allow cloud"):
        sting("warm lo-fi", seconds=8)
    fake = _FakeComposer()
    res = sting("warm lo-fi, upright bass", seconds=8, allow_cloud=True, out_dir=tmp_path, provider=fake)
    assert len(fake.plans) == 1 and abs(res.measured_s - 8.0) < 0.002
    assert "upright bass" in fake.plans[0]["positive_global_styles"]


# ── pitch ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("f0", [90.0, 180.0, 440.0])
def test_pitch_tracker_finds_the_fundamental(f0):
    from navig_audio.lab.pitch import median_f0

    got = median_f0(_voice(f0, 1.0, 900), SR)
    assert got is not None and abs(got - f0) / f0 < 0.01
