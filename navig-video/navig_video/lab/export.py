"""Platform export gate: size, frame rate, codecs, length, safe areas and loudness in one pass.

Each platform's spec is a row in :data:`PLATFORMS`. ``check`` reports pass/fail per item;
``fix`` writes a copy that passes: scaled to cover and centre-cropped (or padded with
``pad=True``), at an allowed frame rate, H.264/AAC, and the sound levelled to the platform's
loudness with a true-peak ceiling. ``preview`` draws the platform's UI zones over a frame so
you can see what the buttons and captions will cover.
"""

from __future__ import annotations

import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from navig_video.lab.common import VideoLabError, ffmpeg, out_name, probe

# size, allowed fps range, max seconds, LUFS, true peak, UI zones (x, y, w, h as fractions)
PLATFORMS: dict[str, dict[str, Any]] = {
    "tiktok": {"size": (1080, 1920), "fps": (24, 60), "max_s": 600, "lufs": -14, "tp": -1.0,
               "zones": [(0, 0, 1, 0.08, "top bar"), (0.86, 0.35, 0.14, 0.45, "buttons"), (0, 0.8, 1, 0.2, "caption + music")]},
    "reels": {"size": (1080, 1920), "fps": (24, 60), "max_s": 900, "lufs": -14, "tp": -1.0,
              "zones": [(0, 0, 1, 0.07, "top bar"), (0.87, 0.45, 0.13, 0.4, "buttons"), (0, 0.82, 1, 0.18, "caption")]},
    "shorts": {"size": (1080, 1920), "fps": (24, 60), "max_s": 180, "lufs": -14, "tp": -1.0,
               "zones": [(0, 0, 1, 0.07, "top bar"), (0.86, 0.4, 0.14, 0.45, "buttons"), (0, 0.84, 1, 0.16, "title")]},
    "youtube": {"size": (1920, 1080), "fps": (24, 60), "max_s": 12 * 3600, "lufs": -14, "tp": -1.0,
                "zones": [(0, 0.88, 1, 0.12, "player controls")]},
    # IG + Telegram stories: one card is at most 60 s; zones from wave1 NETWORK-MATRIX (top 250 / bottom 420 px)
    "story": {"size": (1080, 1920), "fps": (24, 60), "max_s": 60, "lufs": -14, "tp": -1.0,
              "zones": [(0, 0, 1, 0.13, "progress + profile"), (0, 0.78, 1, 0.22, "reply bar")]},
    "instagram-feed": {"size": (1080, 1350), "fps": (24, 60), "max_s": 3600, "lufs": -14, "tp": -1.0, "zones": []},
    "square": {"size": (1080, 1080), "fps": (24, 60), "max_s": 3600, "lufs": -14, "tp": -1.0, "zones": []},
    "broadcast": {"size": (1920, 1080), "fps": (25, 25), "max_s": 6 * 3600, "lufs": -23, "tp": -1.0,
                  "zones": [(0.05, 0.05, 0.9, 0.9, "title safe (inside)")]},
}


@dataclass
class Item:
    id: str
    ok: bool
    value: str
    want: str


@dataclass
class ExportReport:
    source: str
    platform: str
    items: list[Item]
    output: str | None = None
    preview: str | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(i.ok for i in self.items)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "ok": self.ok}


def check(src: Path | str, platform: str) -> ExportReport:
    from navig_audio.mastering.loudness import LoudnessError, measure

    if platform not in PLATFORMS:
        raise VideoLabError(f"platform is one of {', '.join(PLATFORMS)}")
    spec = PLATFORMS[platform]
    path = Path(src)
    info = probe(path)
    w, h = spec["size"]
    lo, hi = spec["fps"]
    items = [
        Item("size", (info.width, info.height) == (w, h), f"{info.width}×{info.height}", f"{w}×{h}"),
        Item("frame_rate", lo - 0.01 <= info.fps <= hi + 0.01, f"{info.fps:g} fps", f"{lo}–{hi} fps" if lo != hi else f"{lo} fps"),
        Item("video_codec", info.vcodec == "h264" and info.pix_fmt in ("yuv420p", "yuvj420p"), f"{info.vcodec} {info.pix_fmt}",
             "h264 yuv420p"),
        Item("length", info.duration <= spec["max_s"], f"{info.duration:.1f} s", f"≤ {spec['max_s']} s"),
    ]
    if info.has_audio:
        items.append(Item("audio_codec", info.acodec == "aac", str(info.acodec), "aac"))
        try:
            m = measure(path)
            items.append(Item("loudness", abs(m.lufs - spec["lufs"]) <= 1.0, f"{m.lufs:.1f} LUFS", f"{spec['lufs']} LUFS ±1"))
            items.append(Item("true_peak", m.true_peak <= spec["tp"] + 0.05, f"{m.true_peak:+.1f} dBTP", f"≤ {spec['tp']:+.0f} dBTP"))
        except LoudnessError as exc:
            items.append(Item("loudness", False, "unreadable", str(exc)))
    return ExportReport(str(path), platform, items)


def preview(src: Path | str, platform: str, *, out_dir: Path | str | None = None) -> Path:
    from navig_media_core.media.video_edit import escape_filter_path  # noqa: F401 — same filter-safety rules

    spec = PLATFORMS[platform]
    path = Path(src)
    info = probe(path)
    w, h = spec["size"]
    draws = [f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"]
    for (x, y, zw, zh, _label) in spec["zones"]:
        draws.append(f"drawbox=x={int(x * w)}:y={int(y * h)}:w={int(zw * w)}:h={int(zh * h)}:color=red@0.35:t=fill")
    dst = out_name(path, out_dir, f"{platform}-safe-areas", ".png")
    ffmpeg("-ss", f"{info.duration / 3:.2f}", "-i", str(path), "-frames:v", "1", "-vf", ",".join(draws), str(dst),
           what="drawing the safe areas")
    return dst


def fix(src: Path | str, platform: str, *, pad: bool = False, out_dir: Path | str | None = None) -> ExportReport:
    return _deliver(src, platform, pad=pad, out_dir=out_dir)


def _deliver(src: Path | str, platform: str, *, pad: bool = False, out_dir: Path | str | None = None,
             dst: Path | None = None, extra_vf: str = "", fill: bool = False) -> ExportReport:
    from navig_audio.mastering.master import to_loudness

    if platform not in PLATFORMS:
        raise VideoLabError(f"platform is one of {', '.join(PLATFORMS)}")
    rep = check(src, platform)
    spec = PLATFORMS[platform]
    path = Path(src)
    info = probe(path)
    w, h = spec["size"]
    lo, hi = spec["fps"]
    fps = min(max(info.fps, lo), hi)
    if fill:
        # the whole picture, sharp, over a blurred cover of itself: a vertical take in a
        # wide frame (or the reverse) keeps its captions and its subject
        vf = (f"split[bgs][fgs];[bgs]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
              f"boxblur=24:2,eq=brightness=-0.12[bg];"
              f"[fgs]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
              f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1")
    elif pad:
        vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1"
    else:
        vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"
    if extra_vf:
        vf = f"{extra_vf},{vf}"
    dst = dst or out_name(path, out_dir, platform, ".mp4")
    with tempfile.TemporaryDirectory(prefix="navig-export-") as td:
        def encode(margin_db: float | None) -> None:
            audio_args: list[str] = ["-an"]
            if info.has_audio:
                raw, lev = Path(td) / "a.wav", Path(td) / "lev.wav"
                if not raw.exists():
                    ffmpeg("-i", str(path), "-vn", "-c:a", "pcm_s24le", str(raw), what="reading the sound")
                extra = {} if margin_db is None else {"margin_db": margin_db}
                to_loudness(raw, lev, lufs=float(spec["lufs"]), tp=float(spec["tp"]), **extra)
                audio_args = ["-i", str(lev), "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "192k"]
            ffmpeg("-i", str(path), *audio_args, "-vf", vf, "-r", f"{fps:g}", "-c:v", "libx264", "-preset", "medium",
                   "-crf", "19", "-pix_fmt", "yuv420p", "-t", f"{min(info.duration, spec['max_s']):.3f}", str(dst),
                   what="encoding for the platform")

        encode(None)
        out = check(dst, platform)
        # The limiter's margin is tuned for an mp3 master; the AAC encode of a quiet take
        # lifted ~17 dB overshoots it (measured: -0.6 dBTP against -1). Widen the margin by
        # what the ENCODED file actually overshot, and encode again — at most twice.
        margin = None
        for _ in range(2):
            tp_item = next((i for i in out.items if i.id == "true_peak"), None)
            if not info.has_audio or tp_item is None or tp_item.ok:
                break
            from navig_audio.mastering.loudness import measure
            from navig_audio.mastering.master import TP_MARGIN_DB

            over = measure(dst).true_peak - float(spec["tp"])
            margin = (margin or TP_MARGIN_DB) + max(over, 0.1) + 0.2
            encode(margin)
            out = check(dst, platform)
        if margin is not None:
            out.notes.append(f"limiter margin widened to {margin:.1f} dB to hold the true peak after the AAC encode")
    out.output = str(dst)
    if not pad and not fill and (info.width / info.height) != (w / h):
        out.notes.append("cropped to fill the frame (use --pad to keep the whole picture with bars)")
    if info.duration > spec["max_s"]:
        out.notes.append(f"cut to the platform's {spec['max_s']} s limit")
    out.notes.insert(0, f"before: {sum(not i.ok for i in rep.items)} item(s) failed")
    return out


# ── variant: one master → one distinct, passing file per destination ──────────────────
#: Destinations ``variant`` renders when none are named — the vertical + wide set a
#: single take is cut into (wave1 NETWORK-MATRIX). ``square``/``broadcast`` are opt-in.
DEFAULT_VARIANTS = ("tiktok", "reels", "shorts", "story", "youtube", "instagram-feed")


#: Above this aspect-ratio change a centre-crop throws away the caption or the subject
#: (9:16 → 4:5 keeps 70 % of the height; 9:16 → 16:9 keeps 32 %), so ``variant`` fills.
FILL_ABOVE = 1.25


def needs_fill(src_aspect: float, size: tuple[int, int]) -> bool:
    dst_aspect = size[0] / size[1]
    change = max(src_aspect, dst_aspect) / min(src_aspect, dst_aspect)
    return change > FILL_ABOVE


def variant_seed(platform: str) -> int:
    """A stable, per-destination grain seed: the same master always yields the same file
    for one platform, and never the same file for two (publish_kit.variant's rule)."""
    import zlib

    return zlib.crc32(platform.encode()) % 997 + 1


@dataclass
class VariantReport:
    source: str
    lang: str | None
    outputs: list[ExportReport]
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.outputs) and all(o.ok for o in self.outputs) and not self.notes

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "lang": self.lang, "ok": self.ok, "notes": self.notes,
                "outputs": [o.to_dict() for o in self.outputs]}


def variant(src: Path | str, platforms: list[str] | tuple[str, ...] | None = None, *,
            lang: str | None = None, pad: bool = False, out_dir: Path | str | None = None) -> VariantReport:
    """Cut one master into a delivery file per destination.

    Each file is its own encode — a 1.5 % reframe and a fresh grain seeded per destination —
    so no two networks receive byte-identical (or perceptually identical-hash) uploads, and
    each one passes that platform's :func:`check`. Names: ``<stem>[.<lang>].<platform>.mp4``.
    """
    import hashlib

    path = Path(src)
    if not path.is_file():
        raise VideoLabError(f"no such master: {path}")
    wanted = list(platforms or DEFAULT_VARIANTS)
    unknown = [p for p in wanted if p not in PLATFORMS]
    if unknown:
        raise VideoLabError(f"unknown destination(s) {', '.join(unknown)} — a destination is one of {', '.join(PLATFORMS)}")
    base = Path(out_dir) if out_dir else path.parent / f"{path.stem}-variants"
    base.mkdir(parents=True, exist_ok=True)
    tag = f".{lang}" if lang else ""
    info = probe(path)
    src_aspect = info.width / max(info.height, 1)
    outputs: list[ExportReport] = []
    for platform in dict.fromkeys(wanted):          # de-dupe, keep order
        reframe = "crop=iw*0.985:ih*0.985:(iw-iw*0.985)/2:(ih-ih*0.985)/2"
        grain = f"noise=alls=2:allf=t:all_seed={variant_seed(platform)}"
        dst = base / f"{path.stem}{tag}.{platform}.mp4"
        fill = not pad and needs_fill(src_aspect, PLATFORMS[platform]["size"])
        rep = _deliver(path, platform, pad=pad, dst=dst, extra_vf=f"{reframe},{grain}", fill=fill)
        if fill:
            rep.notes.append("framed over a blurred fill (aspect changed too much to crop)")
        outputs.append(rep)
    report = VariantReport(str(path), lang, outputs)
    digests: dict[str, str] = {}
    for o in outputs:
        if o.output:
            h = hashlib.sha256(Path(o.output).read_bytes()).hexdigest()
            if h in digests:
                report.notes.append(f"{o.platform} is byte-identical to {digests[h]}")
            digests[h] = o.platform
    return report
