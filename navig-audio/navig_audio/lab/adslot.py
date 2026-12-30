"""Sponsor slots: find natural places for an ad, then drop the read in, level-matched.

A slot is a sentence end followed by a pause of at least ``min_pause`` seconds — the place a
host would naturally say "after this…". By default one slot is picked near 25 %, 50 % and
75 % of the episode. The ad read is matched to the episode's loudness, gets 0.3 s of the
episode's own room tone either side, and joins with crossfades. With a music bed, the bed
ducks under the read (sidechain). The output carries a "Sponsor" chapter for each slot.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from navig_audio.lab.common import LabError, ffmpeg, load, mmss, out_name, save, sentences, words

PAD_S = 0.3
XFADE_S = 0.02


@dataclass
class Slot:
    at: float  # seconds in the original
    pause_s: float
    after: str  # the sentence it follows


@dataclass
class AdResult:
    source: str
    slots: list[Slot]
    output: str | None = None
    inserted_at: list[float] = field(default_factory=list)  # seconds in the output
    ad_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def find_slots(ws: list[dict], duration: float, *, at: list[float] | None = None, count: int = 3,
               min_pause: float = 0.5) -> list[Slot]:
    sents = sentences(ws, gap_s=0.4)
    cands = []
    for a, b in zip(sents, sents[1:]):
        gap = b.start - a.end
        if gap >= min_pause and a.text.rstrip().endswith((".", "?", "!", "…")):
            cands.append(Slot(round(a.end + min(gap / 2, 0.4), 3), round(gap, 2), a.text[-80:]))
    if not cands:
        return []
    targets = at if at else [duration * (k + 1) / (count + 1) for k in range(count)]
    chosen: list[Slot] = []
    for t in targets:
        best = min(cands, key=lambda c: abs(c.at - t))
        if best not in chosen and abs(best.at - t) <= max(30.0, duration * 0.15):
            chosen.append(best)
    return sorted(chosen, key=lambda s: s.at)


def _match_level(ad: np.ndarray, sr: int, ref_lufs: float, td: Path) -> np.ndarray:
    from navig_audio.mastering.loudness import measure

    p = save(ad, sr, td / "ad.wav", codec="pcm_f32le")
    lufs = measure(p).lufs
    if not np.isfinite(lufs):
        raise LabError("the ad read is silent")
    return ad * 10 ** ((ref_lufs - lufs) / 20)


def insert_ads(src: Path | str, ad: Path | str, *, at: list[float] | None = None, count: int = 3, bed: Path | str | None = None,
               out_dir: Path | str | None = None, word_list: list[dict] | None = None, model: str = "small") -> AdResult:
    from navig_audio.mastering.loudness import measure

    path = Path(src)
    x, sr = load(path)
    duration = x.shape[1] / sr
    ws = word_list if word_list is not None else words(path, model=model)[0]
    slots = find_slots(ws, duration, at=at, count=count)
    if not slots:
        raise LabError("no natural pause after a sentence was found — pass times with --at")
    a_x, _ = load(ad, sr=sr)
    if a_x.shape[0] != x.shape[0]:
        a_x = np.repeat(a_x.mean(0)[None], x.shape[0], axis=0)
    ep_lufs = measure(path).lufs
    with tempfile.TemporaryDirectory(prefix="navig-ad-") as td:
        tmp = Path(td)
        read = _match_level(a_x, sr, ep_lufs, tmp)
        if bed:
            b_x, _ = load(bed, sr=sr)
            if b_x.shape[0] != x.shape[0]:
                b_x = np.repeat(b_x.mean(0)[None], x.shape[0], axis=0)
            reps = int(np.ceil(read.shape[1] / max(b_x.shape[1], 1)))
            b_x = np.tile(b_x, (1, reps))[:, : read.shape[1]]
            v = save(read, sr, tmp / "v.wav", codec="pcm_f32le")
            bb = save(b_x * 10 ** (-14 / 20), sr, tmp / "b.wav", codec="pcm_f32le")
            mixed = tmp / "m.wav"
            ffmpeg("-i", str(v), "-i", str(bb), "-filter_complex",
                   "[0:a]asplit=2[v][key];[1:a][key]sidechaincompress=threshold=0.02:ratio=10:attack=15:release=300[d];"
                   "[v][d]amix=inputs=2:normalize=0:duration=first[o]", "-map", "[o]", "-c:a", "pcm_f32le", str(mixed),
                   what="ducking the bed")
            read, _ = load(mixed)
        try:
            from navig_audio.lab.roomtone import extract

            room = extract(x, sr, seconds=PAD_S)
        except LabError:
            room = np.zeros((x.shape[0], int(PAD_S * sr)), np.float32)
        block = np.concatenate([room, read, room], axis=1)
        xf = int(XFADE_S * sr)
        t = np.linspace(0, np.pi / 2, xf)
        fin, fout = (np.sin(t) ** 2).astype(np.float32), (np.cos(t) ** 2).astype(np.float32)
        pieces, pos, inserted = [], 0, []
        out_len = 0
        for s in slots:
            cut = int(s.at * sr)
            seg = x[:, pos:cut].copy()
            blk = block.copy()
            if seg.shape[1] > xf:
                seg[:, -xf:] *= fout
                blk[:, :xf] *= fin
            pieces.append(seg)
            out_len += seg.shape[1]
            inserted.append(round(out_len / sr, 3))
            blk[:, -xf:] *= fout
            pieces.append(blk)
            out_len += blk.shape[1]
            pos = cut
        last = x[:, pos:].copy()
        if last.shape[1] > xf:
            last[:, :xf] *= fin
        pieces.append(last)
        y = np.concatenate(pieces, axis=1)
        peak = np.abs(y).max()
        if peak > 0.98:
            y *= 0.98 / peak
        raw = save(y, sr, tmp / "out.wav")
        dst = out_name(path, out_dir, "with-ads", ".m4a")
        dst.unlink(missing_ok=True)
        meta = [";FFMETADATA1"]
        ad_s = block.shape[1] / sr
        marks = sorted([(0.0, "Episode")] + [(t0, "Sponsor") for t0 in inserted] + [(t0 + ad_s, "Episode") for t0 in inserted])
        total = y.shape[1] / sr
        for (t0, title), nxt in zip(marks, marks[1:] + [(total, "")]):
            if nxt[0] - t0 > 0.05:
                meta += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(t0 * 1000)}", f"END={int(nxt[0] * 1000)}", f"title={title}"]
        mf = tmp / "meta.txt"
        mf.write_text("\n".join(meta) + "\n", encoding="utf-8")
        ffmpeg("-i", str(raw), "-i", str(mf), "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1",
               "-c:a", "aac", "-b:a", "192k", str(dst), what="writing the episode")
    res = AdResult(str(path), slots, str(dst), inserted, round(ad_s, 2))
    (dst.parent / (dst.name + ".json")).write_text(json.dumps(res.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    return res


def describe(slots: list[Slot]) -> list[str]:
    return [f"{mmss(s.at)} after “…{s.after[-50:]}” ({s.pause_s:.1f} s pause)" for s in slots]
