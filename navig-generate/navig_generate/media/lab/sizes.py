"""Platform sizes: crop (or pad) one image to every size a platform wants.

The crop centre follows what the picture is *of*: the salience peak (spectral residual on
the luma plane, numpy only), moved to the mean of any faces OpenCV finds when it happens
to be importable. ``pad`` keeps the whole frame instead, letterboxed. Nothing exists yet
in the tree for this (the vertical 1080×1920 hard-codes in navig-pipeline are for video),
so the table lives here.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from .common import LabError, face_boxes, load, out_name, save

# name → (width, height)
PLATFORM_SIZES: dict[str, tuple[int, int]] = {
    "instagram-square": (1080, 1080),
    "instagram-portrait": (1080, 1350),
    "story": (1080, 1920),
    "tiktok": (1080, 1920),
    "youtube-thumbnail": (1280, 720),
    "youtube-thumb": (1280, 720),
    "x-post": (1600, 900),
    "og": (1200, 630),
    "linkedin": (1200, 627),
    "wallpaper-1080": (1920, 1080),
}
SALIENCY_SIDE = 160  # px — the long side the salience map is computed at


@dataclass
class SizeOut:
    name: str
    width: int
    height: int
    output: str
    focus: str  # what the crop centred on


@dataclass
class SizesResult:
    source: str
    outputs: list[SizeOut]
    sheet: str | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve_targets(names: list[str] | None) -> list[str]:
    if not names:
        return [k for k in PLATFORM_SIZES if not k.endswith("-thumb")]
    out = []
    for n in names:
        key = n.strip().lower()
        if key not in PLATFORM_SIZES:
            raise LabError(f"unknown platform size {n!r} — one of {', '.join(PLATFORM_SIZES)}")
        if key not in out:
            out.append(key)
    return out


def saliency_focus(img: Image.Image) -> tuple[float, float]:
    """The picture's most distinctive region: spectral residual on luma (0..1, 0..1)."""
    # The LONG side is bounded, not the width: a 3×900 strip scaled to 160 px wide was
    # 160×48000, and the smoothing below asked for 96 GiB.
    fit = SALIENCY_SIDE / max(img.width, img.height)
    small = img.convert("L").resize((max(1, round(img.width * fit)), max(1, round(img.height * fit))),
                                    Image.Resampling.BILINEAR)
    a = np.asarray(small, dtype="float64")
    a -= a.mean()
    spec = np.fft.fft2(a)
    residual = spec * (np.abs(spec) > np.abs(spec).mean())  # keep the salient frequencies
    sm = np.fft.ifft2(residual).real
    energy = sm ** 2
    # smooth so one noisy pixel cannot steer the crop
    k = max(3, min(energy.shape) // 8)
    # Padding by k then a (2k+1) box mean gives one value per ORIGINAL pixel, centred on it —
    # the peak index is already in image coordinates (adding k again shifted every crop
    # down-right by k pixels: 7 % / 12 % of a 16:9 frame). Summed-area table: O(pixels),
    # where a sliding-window view materialised (2k+1)² copies of the frame.
    n = 2 * k + 1
    pad = np.pad(energy, k, mode="edge")
    sat = np.pad(pad.cumsum(0).cumsum(1), ((1, 0), (1, 0)))
    sm_energy = (sat[n:, n:] - sat[:-n, n:] - sat[n:, :-n] + sat[:-n, :-n]) / (n * n)
    idx = int(np.argmax(sm_energy))
    cy, cx = np.unravel_index(idx, sm_energy.shape)
    return (cx + 0.5) / sm_energy.shape[1], (cy + 0.5) / sm_energy.shape[0]


@dataclass
class Focus:
    """Where a crop should look. Fractions of the frame (0..1)."""

    x: float
    y: float
    label: str
    note: str = ""
    keep: tuple[float, float, float, float] | None = None  # every face: kept whole when it fits
    primary: tuple[float, float] | None = None              # the largest face: kept when they don't


def _focus(img: Image.Image) -> Focus:
    """Faces when a detector is present, else the busiest region."""
    boxes = face_boxes(img)
    if boxes:
        W, H = img.width, img.height
        cx = float(np.mean([x + w / 2 for x, y, w, h in boxes])) / W
        cy = float(np.mean([y + h / 2 for x, y, w, h in boxes])) / H
        keep = (min(x for x, _, _, _ in boxes) / W, min(y for _, y, _, _ in boxes) / H,
                max(x + w for x, _, w, _ in boxes) / W, max(y + h for _, y, _, h in boxes) / H)
        x, y, w, h = max(boxes, key=lambda b: b[2] * b[3])
        return Focus(cx, cy, f"{len(boxes)} face(s)", keep=keep, primary=((x + w / 2) / W, (y + h / 2) / H))
    cx, cy = saliency_focus(img)
    note = ("no face detector available here (navig-explore not installed, or its model could not be fetched) — cropped on the busiest region" if boxes is None
            else "no face found — cropped on the busiest region")
    return Focus(cx, cy, "salience", note)


def _start(centre: float, n: int, t: int, keep: tuple[float, float] | None,
           primary: float | None) -> int:
    """First pixel of a ``t``-wide window on an ``n``-wide axis.

    Centred on ``centre``, then moved as little as possible so the whole ``keep`` span is
    inside; a span wider than the window centres on ``primary`` instead. The mean of two
    faces at opposite edges is the empty middle: a portrait crop of a wide two-person photo
    cut both of them off.
    """
    start = centre * n - t / 2
    if keep is not None:
        k0, k1 = keep[0] * n, keep[1] * n
        if k1 - k0 <= t:
            start = min(max(start, k1 - t), k0)
        elif primary is not None:
            start = primary * n - t / 2
    return int(max(0, min(round(start), n - t)))


def crop_to(img: Image.Image, size: tuple[int, int], *, centre: tuple[float, float], pad: bool,
            keep: tuple[float, float, float, float] | None = None,
            primary: tuple[float, float] | None = None) -> tuple[Image.Image, str]:
    tw, th = size
    if pad:
        # Fit the whole frame, scaling UP as well as down: ``thumbnail`` only shrinks, so a
        # 200×100 logo sat as a 1 % stamp in the middle of a 1080×1920 story.
        fit = min(tw / img.width, th / img.height)
        fitted = img.resize((max(1, min(tw, round(img.width * fit))), max(1, min(th, round(img.height * fit)))),
                            Image.Resampling.LANCZOS)
        clear = img.mode == "RGBA"  # transparency stays transparent; opaque pictures get black bars
        out = Image.new("RGBA" if clear else "RGB", size, (0, 0, 0, 0) if clear else (0, 0, 0))
        out.paste(fitted, ((tw - fitted.width) // 2, (th - fitted.height) // 2), fitted if clear else None)
        return out, "padded"
    sw, sh = img.size
    scale = max(tw / sw, th / sh)
    nw, nh = max(tw, int(round(sw * scale))), max(th, int(round(sh * scale)))
    scaled = img.resize((nw, nh), Image.Resampling.LANCZOS)
    x0 = _start(centre[0], nw, tw, (keep[0], keep[2]) if keep else None, primary[0] if primary else None)
    y0 = _start(centre[1], nh, th, (keep[1], keep[3]) if keep else None, primary[1] if primary else None)
    return scaled.crop((x0, y0, x0 + tw, y0 + th)), "cover-crop"


def sizes(src: Path | str, *, targets: list[str] | None = None, pad: bool = False,
          out_dir: Path | str | None = None, sheet: bool = True) -> SizesResult:
    names = resolve_targets(targets)
    path = Path(src)
    img = load(path)[0]
    f = _focus(img)
    notes = [f.note] if f.note else []
    outs: list[SizeOut] = []
    grow = min if pad else max  # pad fits the frame inside, a crop covers it
    small = [n for n in names if grow(PLATFORM_SIZES[n][0] / img.width, PLATFORM_SIZES[n][1] / img.height) > 2]
    if small:
        notes.append(f"the source ({img.width}×{img.height}) is enlarged more than 2× for "
                     f"{', '.join(small)} — expect softness; `navig generate restore` upscales with detail")
    for name in names:
        size = PLATFORM_SIZES[name]
        cropped, how = crop_to(img, size, centre=(f.x, f.y), pad=pad, keep=f.keep, primary=f.primary)
        outs.append(SizeOut(name, size[0], size[1], save(cropped, out_name(path, out_dir, name, ".png")), f.label))
    res = SizesResult(str(path), outs, notes=notes)
    if sheet and len(outs) > 1:
        from .. import processing  # noqa: PLC0415

        if processing.pillow_available():
            res.sheet = processing.contact_sheet([o.output for o in outs], out_name(path, out_dir, "sizes", ".png"),
                                                 cols=min(4, len(outs)), cell=176, label=True)
    return res
