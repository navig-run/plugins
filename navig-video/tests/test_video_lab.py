"""Video Lab: tighten, captions, reframe, beat-cut, b-roll, colour match, recap, stabilise, export
checks, lip-sync. Synthetic clips made with ffmpeg; fake providers; no network."""

from __future__ import annotations

import json
import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
pytest.importorskip("navig_audio")
pytest.importorskip("navig_media_core")
pytest.importorskip("cv2")
SR = 44100


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def _wav(path: Path, x: np.ndarray, sr: int = SR) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return path


def _voice(dur: float, f0: float = 150.0, amp: float = 0.3) -> np.ndarray:
    t = np.arange(int(dur * SR)) / SR
    v = sum((1 / k) * np.sin(2 * np.pi * k * f0 * t) for k in range(1, 15))
    return amp * v / np.abs(v).max() * (0.6 + 0.4 * np.abs(np.sin(2 * np.pi * 2 * t)))


def _clip(path: Path, *, dur: float = 6.0, src: str = "testsrc2", size: str = "640x360", audio: Path | None = None,
          vf: str | None = None) -> Path:
    sep = ":" if "=" in src else "="
    args = ["-f", "lavfi", "-i", f"{src}{sep}size={size}:rate=25:duration={dur}"]
    if audio:
        args += ["-i", str(audio), "-shortest"]
    if vf:
        args += ["-vf", vf]
    args += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if audio:
        args += ["-c:a", "aac"]
    _ff(*args, str(path))
    return path


def _dur(p: str | Path, stream: str = "v") -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", f"{stream}:0", "-show_entries", "stream=duration",
                          "-of", "csv=p=0", str(p)], capture_output=True, text=True).stdout.strip()
    return float(out or 0)


def _size(p: str | Path) -> str:
    return subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                           "-of", "csv=p=0", str(p)], capture_output=True, text=True).stdout.strip()


# ── tighten ──────────────────────────────────────────────────────────


def test_tighten_cuts_picture_and_sound_by_the_same_spans(tmp_path):
    from navig_video.lab.tighten import tighten

    x = np.concatenate([_voice(1.5), np.zeros(int(3.0 * SR)), _voice(1.5)])  # a 3 s pause
    vid = _clip(tmp_path / "talk.mp4", dur=6.0, audio=_wav(tmp_path / "a.wav", x))
    ws = [{"word": "Hello", "start": 0.0, "end": 0.7}, {"word": "there.", "start": 0.8, "end": 1.5},
          {"word": "um,", "start": 4.5, "end": 4.9}, {"word": "bye.", "start": 5.0, "end": 6.0}]
    res = tighten(vid, out_dir=tmp_path / "o", word_list=ws)
    assert res.output and res.removed_s > 2.5
    v, a = _dur(res.output, "v"), _dur(res.output, "a")
    assert abs(v - a) < 0.08 and abs(v - res.duration_after) < 0.1  # picture and sound cut together
    assert _dur(vid) - v > 2.5


# ── captions ─────────────────────────────────────────────────────────


def _words(n: int = 14) -> list[dict]:
    out, t = [], 0.0
    for i in range(n):
        w = f"word{i}" + ("." if i % 5 == 4 else "")
        out.append({"word": w, "start": round(t, 2), "end": round(t + 0.3, 2)})
        t += 0.35
    return out


def test_cues_break_at_sentences_and_write_srt_vtt(tmp_path):
    from navig_video.lab.captions import make_cues, to_srt, to_vtt

    cues = make_cues(_words())
    assert cues[0].text.endswith("word4.") and all(len(c.text) <= 48 for c in cues)
    srt, vtt = to_srt(cues), to_vtt(cues)
    assert srt.startswith("1\n00:00:00,000 --> ") and vtt.startswith("WEBVTT\n\n00:00:00.000 --> ")


def test_captions_translate_keeps_timings_and_burns_in(tmp_path):
    from navig_video.lab.captions import captions

    vid = _clip(tmp_path / "v.mp4", dur=5.0, audio=_wav(tmp_path / "a.wav", _voice(5.0)))
    seen = {}

    def fake_ask(prompt, system):
        batch = json.loads(prompt[prompt.index("["):])
        seen["n"] = len(batch)
        return json.dumps([f"FR {s}" for s in batch])

    res = captions(vid, style="box", translate="fr", out_dir=tmp_path / "o", word_list=_words(), ask=fake_ask)
    fr = Path(res.files["fr.srt"]).read_text(encoding="utf-8")
    en = Path(res.files["en.srt"]).read_text(encoding="utf-8")
    assert "FR word0" in fr and fr.splitlines()[1] == en.splitlines()[1]  # same timings
    assert Path(res.files["video"]).exists() and abs(_dur(res.files["video"]) - 5.0) < 0.2


def test_captions_refuse_a_short_translation(tmp_path):
    from navig_video.lab.captions import VideoLabError, captions

    vid = _clip(tmp_path / "v.mp4", dur=5.0, audio=_wav(tmp_path / "a.wav", _voice(5.0)))
    with pytest.raises(VideoLabError, match="different number"):
        captions(vid, translate="fr", burn=False, word_list=_words(), ask=lambda p, system: json.dumps(["only one"]))


# ── reframe ──────────────────────────────────────────────────────────


def test_reframe_follows_the_speaking_face(tmp_path, monkeypatch):
    import navig_video.lab.reframe as rf

    vid = _clip(tmp_path / "w.mp4", dur=6.0, size="1280x720")
    calls = {"n": 0}

    def fake_detector():
        def run(img):
            calls["n"] += 1
            w = img.shape[1]
            left, right = (int(w * 0.18), 120, 80, 80), (int(w * 0.72), 120, 80, 80)
            return [left, right]
        return run, "fake"

    real_track = rf.track

    def track(path, info, detect):
        pth, seen, sw = real_track(path, info, detect)
        return pth, seen, sw

    monkeypatch.setattr(rf, "_detector", fake_detector)
    monkeypatch.setattr(rf, "track", track)
    res = rf.reframe(vid, to="9:16", out_dir=tmp_path / "o")
    assert _size(res.output) == "1080,1920" and calls["n"] > 20
    assert all(0.0 <= x <= 1.0 for _, x in res.path)
    xs = [x for _, x in res.path]
    assert max(abs(b - a) for a, b in zip(xs, xs[1:])) <= rf.MAX_PAN / rf.SAMPLE_FPS + 1e-6  # glides, never jumps


# ── beat cut ─────────────────────────────────────────────────────────


def _drums(bpm: float = 120.0, bars: int = 6) -> np.ndarray:
    beat = 60 / bpm
    n = int(bars * 4 * beat * SR) + SR
    x = np.zeros(n)
    t = np.arange(int(0.2 * SR)) / SR
    hit = np.sin(2 * np.pi * (60 + 120 * np.exp(-t * 30)) * t) * np.exp(-t * 18)
    for k in range(bars * 4):
        a = int(k * beat * SR)
        x[a:a + len(hit)] += hit
    return 0.8 * x / np.abs(x).max()


def test_beat_cut_lands_every_cut_on_a_beat(tmp_path):
    from navig_video.lab.beatcut import beat_cut

    folder = tmp_path / "clips"
    folder.mkdir()
    _clip(folder / "a.mp4", dur=8, src="testsrc2")
    _clip(folder / "b.mp4", dur=8, src="testsrc")
    music = _wav(tmp_path / "m.wav", _drums(120, 6))
    res = beat_cut(folder, music, beats_per_shot=2, out_dir=tmp_path / "o", size=(640, 360))
    # The contract is "a cut every N beats, on a real onset" — not a perfect tempo estimate: this
    # tracker reads the synthetic click track at 117.5 BPM, so a hard 0.5 s grid would be wrong.
    from navig_generate.media.beats import detect

    grid = detect(Path(music))
    rhythm = [round(t, 3) for t in list(grid.beats) + list(grid.onsets)]
    cuts = [round(s.at + res.music_start, 3) for s in res.shots]
    # Every cut lands on the music's rhythm (a tracked beat or a detected onset), and the cuts
    # are evenly spaced — that is what "cut on the beat" promises.
    for c in cuts:
        assert any(abs(c - t) <= 0.06 for t in rhythm), (c, rhythm[:10])
    gaps = [round(b - a, 3) for a, b in zip(cuts, cuts[1:])]
    assert gaps and max(gaps) - min(gaps) < 0.05, gaps
    assert all(g > 0 for g in gaps)
    assert {Path(s.clip).name for s in res.shots} == {"a.mp4", "b.mp4"}
    assert abs(_dur(res.output) - sum(s.length for s in res.shots)) < 0.2


# ── b-roll ───────────────────────────────────────────────────────────


class _FakeBroll:
    def __init__(self):
        self.prompts = []

    async def generate(self, prompt, seconds, aspect, dst):
        self.prompts.append((prompt, aspect))
        _ff("-f", "lavfi", "-i", "color=c=red:size=640x360:rate=25:duration=5", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", str(dst))
        return dst


def test_broll_suggests_then_lays_shots_in_over_the_picture(tmp_path):
    from navig_video.lab.broll import VideoLabError, broll

    vid = _clip(tmp_path / "talk.mp4", dur=8.0, audio=_wav(tmp_path / "a.wav", _voice(8.0)))
    ws = [{"word": w, "start": i * 0.5, "end": i * 0.5 + 0.4} for i, w in enumerate("I built a server rack in my garage.".split())]

    def fake_ask(prompt, system):
        return json.dumps([{"at": 1.5, "seconds": 2.5, "what": "a server rack", "prompt": "a glowing server rack"}])

    listed = broll(vid, word_list=ws, ask=fake_ask)
    assert [s.what for s in listed.suggestions] == ["a server rack"] and listed.output is None
    with pytest.raises(VideoLabError, match="allow cloud"):
        broll(vid, word_list=ws, ask=fake_ask, generate=True)
    fake = _FakeBroll()
    res = broll(vid, word_list=ws, ask=fake_ask, generate=True, allow_cloud=True, provider=fake, out_dir=tmp_path / "o")
    assert fake.prompts == [("a glowing server rack", "16:9")]
    assert abs(_dur(res.output) - 8.0) < 0.2 and abs(_dur(res.output, "a") - 8.0) < 0.2


# ── colour match ─────────────────────────────────────────────────────


def test_color_match_moves_toward_the_reference(tmp_path):
    from navig_video.lab.colormatch import LUT_N, color_match

    cold = _clip(tmp_path / "cold.mp4", dur=3, vf="colorbalance=bs=0.4:bm=0.3:rs=-0.3")
    warm = _clip(tmp_path / "warm.mp4", dur=3, vf="colorbalance=rs=0.4:rm=0.3:bs=-0.3")
    res = color_match(cold, warm, out_dir=tmp_path / "o")
    assert res.delta_e_after < res.delta_e_before * 0.6, res.to_dict()
    lines = Path(res.lut).read_text(encoding="ascii").splitlines()
    assert sum(1 for ln in lines if ln and ln[0].isdigit()) == LUT_N ** 3
    assert Path(res.output).exists()


# ── recap ────────────────────────────────────────────────────────────


def test_recap_picks_the_lively_part(tmp_path):
    from navig_video.lab.recap import recap

    audio = np.concatenate([_voice(10, amp=0.03), _voice(5, amp=0.6), _voice(15, amp=0.03)])
    still = _clip(tmp_path / "still.mp4", dur=30, src="color=c=gray", audio=_wav(tmp_path / "a.wav", audio))
    res = recap(still, seconds=4, out_dir=tmp_path / "o")
    assert any(m.start < 15 and m.end > 10 for m in res.moments), [m.__dict__ for m in res.moments]
    assert abs(_dur(res.output) - res.seconds) < 0.3
    with pytest.raises(Exception, match="shorter than the source"):
        recap(still, seconds=60)


# ── stabilise ────────────────────────────────────────────────────────


def test_stabilize_reduces_measured_shake(tmp_path):
    from navig_video.lab.stabilize import stabilize

    import cv2

    rng = np.random.default_rng(1)  # a still, textured scene, shaken like a handheld camera
    tex = np.zeros((450, 800, 3), np.float32)
    for _ in range(300):
        cv2.circle(tex, (int(rng.integers(0, 800)), int(rng.integers(0, 450))), int(rng.integers(5, 40)),
                   rng.random(3).tolist(), -1)
    cv2.imwrite(str(tmp_path / "tex.png"), (cv2.GaussianBlur(tex, (0, 0), 2) * 255).astype(np.uint8))
    shaky = tmp_path / "shaky.mp4"
    _ff("-loop", "1", "-i", str(tmp_path / "tex.png"), "-t", "5", "-r", "25",
        "-vf", "crop=640:360:'80+18*sin(n*0.7)+6*sin(n*2.1)':'45+12*cos(n*0.9)'",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(shaky))
    res = stabilize(shaky, out_dir=tmp_path / "o")
    assert res.after.shake_px < res.before.shake_px * 0.6, res.to_dict()


# ── export ───────────────────────────────────────────────────────────


def test_export_check_fails_a_landscape_clip_for_tiktok_and_fix_passes(tmp_path):
    from navig_video.lab.export import check, fix, preview

    vid = _clip(tmp_path / "wide.mp4", dur=4, audio=_wav(tmp_path / "a.wav", _voice(4, amp=0.05)))
    rep = check(vid, "tiktok")
    by = {i.id: i.ok for i in rep.items}
    assert not by["size"] and not rep.ok
    fixed = fix(vid, "tiktok", out_dir=tmp_path / "o")
    by2 = {i.id: i.ok for i in fixed.items}
    assert by2["size"] and by2["video_codec"] and by2["loudness"] and by2["true_peak"], fixed.to_dict()
    png = preview(fixed.output, "tiktok", out_dir=tmp_path / "o")
    assert png.exists() and _size(png) == "1080,1920"
    with pytest.raises(Exception, match="platform is one of"):
        check(vid, "myspace")


def test_variant_cuts_one_master_into_distinct_passing_files(tmp_path):
    from navig_video.lab.export import variant

    # a vertical take, like a phone recording
    vid = _clip(tmp_path / "take.mp4", dur=3, size="576x1024",
                audio=_wav(tmp_path / "a.wav", _voice(3, amp=0.05)))
    rep = variant(vid, ["tiktok", "story", "youtube"], lang="fr", out_dir=tmp_path / "v")
    assert rep.ok, rep.to_dict()
    names = sorted(Path(o.output).name for o in rep.outputs)
    assert names == ["take.fr.story.mp4", "take.fr.tiktok.mp4", "take.fr.youtube.mp4"]
    sizes = {o.platform: _size(o.output) for o in rep.outputs}
    assert sizes == {"tiktok": "1080,1920", "story": "1080,1920", "youtube": "1920,1080"}
    # vertical → wide: framed over a blurred fill, never centre-cropped to a strip
    yt = next(o for o in rep.outputs if o.platform == "youtube")
    assert any("blurred fill" in n for n in yt.notes)
    tt = next(o for o in rep.outputs if o.platform == "tiktok")
    assert not any("blurred fill" in n for n in tt.notes)
    # same-size destinations still differ byte-for-byte (own grain seed each)
    assert Path(tt.output).read_bytes() != Path(next(o for o in rep.outputs if o.platform == "story").output).read_bytes()
    with pytest.raises(Exception, match="is one of"):
        variant(vid, ["myspace"], out_dir=tmp_path / "v")


def test_needs_fill_threshold():
    from navig_video.lab.export import needs_fill

    assert not needs_fill(576 / 1024, (1080, 1920))      # 9:16 → 9:16
    assert needs_fill(9 / 16, (1080, 1350))              # 9:16 → 4:5 loses 30 %
    assert needs_fill(9 / 16, (1920, 1080))              # 9:16 → 16:9
    assert not needs_fill(16 / 9, (1920, 1080))


# ── take: one take → every network × language ───────────────────────


def _take_words():
    return [{"word": "Je", "start": 0.2, "end": 0.4}, {"word": "construis", "start": 0.45, "end": 0.9},
            {"word": "une", "start": 0.95, "end": 1.1}, {"word": "ville.", "start": 1.15, "end": 1.6},
            {"word": "Elle", "start": 2.2, "end": 2.4}, {"word": "dort.", "start": 2.45, "end": 2.9}]


def test_take_cuts_every_language_and_destination_and_keeps_edits(tmp_path):
    from navig_video.lab.take import take

    vid = _clip(tmp_path / "desk.mp4", dur=3, size="576x1024",
                audio=_wav(tmp_path / "a.wav", _voice(3, amp=0.05)))
    asked: list[str] = []

    def ask(prompt, system=""):
        asked.append(prompt)
        return json.dumps(["I am building a city.", "It sleeps."])

    out = tmp_path / "pkg"
    rep = take(vid, langs=["fr", "en"], source_lang="fr", voice="architect", platforms=["tiktok", "youtube"],
               out_dir=out, transcriber=lambda wav, lang: _take_words(), ask=ask)
    assert rep.ok, rep.to_dict()
    for lang in ("fr", "en"):
        for net in ("tiktok", "youtube"):
            assert (out / lang / f"desk.{lang}.{net}.mp4").is_file()
        assert (out / f"desk.{lang}.post.md").is_file()
    # the architect chain lowers the voice without slowing it: the pace (and the timings) hold
    assert abs(_dur(out / "_masters" / "desk.fr.mp4", "a") - _dur(vid, "a")) < 0.15
    assert "I am building a city." in (out / "desk.en.post.md").read_text(encoding="utf-8")
    assert len(asked) == 1
    # a human corrects the translation; the re-run keeps it and asks no model
    cues = json.loads((out / "desk.en.cues.json").read_text(encoding="utf-8"))
    cues[0]["text"] = "I build a city."
    (out / "desk.en.cues.json").write_text(json.dumps(cues), encoding="utf-8")

    def no_model(*a, **k):
        raise AssertionError("the model was asked again")

    rep2 = take(vid, langs=["fr", "en"], source_lang="fr", platforms=["tiktok"], out_dir=out,
                transcriber=no_model, ask=no_model)
    assert rep2.ok
    assert "I build a city." in (out / "desk.en.ass").read_text(encoding="utf-8")
    assert json.loads((out / "take.json").read_text(encoding="utf-8"))["ok"] is True


def test_take_brand_law_blocks_a_language_and_fails_closed(tmp_path):
    from navig_video.lab.take import take

    vid = _clip(tmp_path / "desk.mp4", dur=3, size="576x1024",
                audio=_wav(tmp_path / "a.wav", _voice(3, amp=0.05)))
    law = tmp_path / "law.json"
    law.write_text(json.dumps({"sealed": {"$comment": "x", "names": ["Acme"]}, "integrations": {"names": ["Mail"]}}),
                   encoding="utf-8")
    rep = take(vid, langs=["fr", "en"], source_lang="fr", platforms=["tiktok"], out_dir=tmp_path / "pkg",
               brand_law=law, transcriber=lambda wav, lang: _take_words(),
               ask=lambda p, system="": json.dumps(["Built on ACME.", "Check your Mail."]))
    assert not rep.ok
    fr, en = rep.langs
    assert fr.ok and not fr.blocked
    assert en.blocked and "'Acme'" in en.blocked[0] and not en.outputs
    assert not (tmp_path / "pkg" / "en").exists()          # nothing rendered for a blocked language


def test_take_dry_run_writes_nothing_and_refuses_bad_names(tmp_path):
    from navig_video.lab.take import take, voice_filter

    vid = _clip(tmp_path / "desk.mp4", dur=1, size="576x1024")
    rep = take(vid, langs=["ru", "en"], source_lang="fr", out_dir=tmp_path / "pkg", dry_run=True)
    assert rep.ok and [r.lang for r in rep.langs] == ["fr", "ru", "en"]
    assert any("6 destination(s) = 18 file(s)" in n for n in rep.notes)
    assert not (tmp_path / "pkg").exists()
    with pytest.raises(Exception, match="one of"):
        take(vid, langs=["xx"], source_lang="fr", dry_run=True)
    with pytest.raises(Exception, match="one of"):
        voice_filter("chipmunk")
    assert voice_filter("raw") == ""
    a = voice_filter("architect", 48000)
    assert "asetrate=48000*" in a and "aresample=48000" in a


def test_join_elisions_glues_french_apostrophes():
    from navig_video.lab.captions import join_elisions, make_cues

    ws = [{"word": " C", "start": 1.0, "end": 1.2}, {"word": "'est", "start": 1.2, "end": 1.4},
          {"word": " l", "start": 1.4, "end": 1.5}, {"word": "’histoire.", "start": 1.5, "end": 2.0}]
    joined = join_elisions(ws)
    assert [w["word"].strip() for w in joined] == ["C'est", "l’histoire."]
    assert joined[0]["start"] == 1.0 and joined[0]["end"] == 1.4
    assert make_cues(joined)[0].text == "C'est l’histoire."


def test_transcriber_hallucinations_are_dropped_and_reported(tmp_path):
    from navig_video.lab.captions import Cue, drop_hallucinations, is_hallucination
    from navig_video.lab.take import take

    assert is_hallucination("... Sous -titres réalisés par l'Amara .org")
    assert is_hallucination("Subtitles by the Amara.org community")
    assert is_hallucination("Редактор субтитров А.Синецкая")
    assert not is_hallucination("Je construis une ville.")
    assert not is_hallucination("On parle des sous-titres demain.")      # real speech about subtitles stays
    kept, dropped = drop_hallucinations([Cue(0, 1, "Elle dort."), Cue(2, 3, "Sous-titres par Amara.org")])
    assert [c.text for c in kept] == ["Elle dort."] and dropped == ["Sous-titres par Amara.org"]
    _, noise = drop_hallucinations([Cue(0, 1, "..."), Cue(1, 2, "Oui.")])
    assert noise == ["..."]
    # a music-only take: the hallucination is the only "speech" — no captions, nothing translated
    vid = _clip(tmp_path / "m.mp4", dur=2, size="576x1024", audio=_wav(tmp_path / "a.wav", _voice(2, amp=0.05)))
    words = [{"word": "Sous", "start": 0.2, "end": 0.4}, {"word": "-titres", "start": 0.4, "end": 0.6},
             {"word": "réalisés", "start": 0.6, "end": 0.9}, {"word": "par", "start": 0.9, "end": 1.0},
             {"word": "l'Amara", "start": 1.0, "end": 1.3}, {"word": ".org", "start": 1.3, "end": 1.5},
             {"word": "...", "start": 1.6, "end": 1.9}]

    def never(*a, **k):
        raise AssertionError("a hallucination was sent to the translator")

    rep = take(vid, langs=["fr", "en"], source_lang="fr", platforms=["tiktok"], out_dir=tmp_path / "pkg",
               transcriber=lambda wav, lang: words, ask=never)
    assert rep.ok
    assert any("hallucination" in n for n in rep.notes)
    assert not (tmp_path / "pkg" / "m.fr.ass").exists() and not (tmp_path / "pkg" / "m.en.cues.json").exists()


def test_take_captions_clear_the_apps_bottom_furniture():
    from navig_video.lab.captions import Cue
    from navig_video.lab.take import SAFE_BOTTOM, lifted_ass

    doc = lifted_ass([Cue(0, 1, "x")], 1080, 1920)
    style = next(line for line in doc.splitlines() if line.startswith("Style: Cap,"))
    assert style.split(",")[-2] == str(int(1920 * SAFE_BOTTOM))
    # sized by the width too, and wrapped: a long line on a vertical frame becomes two lines
    assert style.split(",")[2] == str(int(1080 * 0.058)) and "WrapStyle: 0" in doc


# ── lip-sync ─────────────────────────────────────────────────────────


class _FakeSync:
    def __init__(self):
        self.calls = []

    async def run(self, video, audio, *, guidance, seed):
        self.calls.append((Path(video).suffix, Path(audio).suffix, guidance))
        return Path(video).read_bytes()


def test_lipsync_needs_consent_and_returns_a_labelled_clip(tmp_path):
    from navig_video.lab.lipsync import VideoLabError, lipsync

    vid = _clip(tmp_path / "dub.mp4", dur=4, audio=_wav(tmp_path / "a.wav", _voice(4)))
    with pytest.raises(VideoLabError, match="allow cloud"):
        lipsync(vid)
    fake = _FakeSync()
    res = lipsync(vid, allow_cloud=True, provider=fake, out_dir=tmp_path / "o")
    assert fake.calls == [(".mp4", ".wav", 1.5)] and res.in_sync
    assert json.loads(Path(res.output + ".json").read_text(encoding="utf-8"))["generated"] is True


def test_no_two_video_commands_share_a_name():
    from collections import Counter

    from navig_video.commands.video import video_app

    names = Counter(c.name or c.callback.__name__ for c in video_app.registered_commands)
    names.update(g.name for g in video_app.registered_groups)
    assert not [n for n, k in names.items() if k > 1], names
