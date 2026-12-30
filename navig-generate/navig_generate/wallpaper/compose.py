"""The pixel layer — pure Pillow/numpy, no OS calls, no navig imports.

One job: take any image and produce a wallpaper that is *exactly* the monitor's pixel
size, cropped where it has to be, with the finishing that makes a generated image sit
on a desktop instead of looking like a file viewer.

The three fits that matter:

    cover    scale to cover, then crop the overflow (never letterboxes; the default)
    blur     cover-scale + heavy blur as the bed, whole image contained on top
    contain  whole image visible, edge colour as the bed

Everything else (grain, vignette, sharpen, sky falloff, corner mark) is optional and
off by default except the finishing that a ~1.5–1.8x upscale needs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter, ImageOps

from navig_generate.wallpaper.fits import ANCHORS, CORNERS, MODES  # stdlib-only, no numpy
from navig_generate.wallpaper.upscale import staged_resize


@dataclass
class ComposeOptions:
    width: int
    height: int
    mode: str = "cover"
    anchor: str = "center"
    grade: bool = True
    sky_falloff: float = 0.0  # 0 = off; 0.42 pulls the zenith to near-black navy
    mark: Path | None = None
    mark_corner: str = "br"
    mark_height: int = 108
    mark_opacity: float = 0.92
    mark_tint: str | None = None  # "#EDF0F5" to recolour the mark, None keeps its own
    mark_margin: int = 72
    jpeg_quality: int = 95
    grain: float = 0.0  # sigma; 0 disables the noise pass
    # "off" | "sr": run the in-process super-resolution model on the source first.
    # Off by default — measured on a night city it came back SOFTER than the staged
    # resize, because this general v3 model smooths fine grain. Never silently on.
    hires: str = "off"
    report: dict = field(default_factory=dict)


def _open_rgb(src: Path) -> Image.Image:
    """Open anything Pillow decodes (PNG/JPEG/WebP), honouring EXIF orientation.

    Recraft hands back WebP bytes under a ``.png`` name, so the format is sniffed from
    the bytes rather than trusted from the suffix.
    """
    with Image.open(src) as handle:
        handle.load()
        im = ImageOps.exif_transpose(handle)
        return im.convert("RGB")


_HIRES = False  # set by compose() from opts.hires


def _modelled_upscale(
    im: Image.Image, width: int, height: int, anchor: str
) -> Image.Image | None:
    """Crop to the target aspect, 4x it with the SR model, then let the frame scale down."""
    from navig_generate.wallpaper import sr  # noqa: PLC0415 — optional, on demand

    if not sr.available():
        return None
    target = width / height
    have = im.width / im.height
    if have > target:  # too wide: trim the sides
        new_w = max(8, round(im.height * target))
        left = (
            0
            if anchor == "left"
            else (im.width - new_w if anchor == "right" else (im.width - new_w) // 2)
        )
        im = im.crop((left, 0, left + new_w, im.height))
    elif have < target:  # too tall: trim top/bottom
        new_h = max(8, round(im.width / target))
        top = (
            0
            if anchor == "top"
            else (im.height - new_h if anchor == "bottom" else (im.height - new_h) // 2)
        )
        im = im.crop((0, top, im.width, top + new_h))
    return sr.upscale(im)


def _cover(im: Image.Image, width: int, height: int, anchor: str) -> Image.Image:
    scale = max(width / im.width, height / im.height)
    if scale > 1.25 and _HIRES:  # modelled upscale instead of interpolation
        im = _modelled_upscale(im, width, height, anchor) or im
    new = (max(1, round(im.width * scale)), max(1, round(im.height * scale)))
    resized = staged_resize(im, new[0], new[1])
    excess_x, excess_y = new[0] - width, new[1] - height

    if anchor == "left":
        dx = 0
    elif anchor == "right":
        dx = excess_x
    else:
        dx = excess_x // 2
    if anchor == "top":
        dy = 0
    elif anchor == "bottom":
        dy = excess_y
    else:
        dy = excess_y // 2
    return resized.crop((dx, dy, dx + width, dy + height))


def _contain(im: Image.Image, width: int, height: int) -> tuple[Image.Image, tuple[int, int]]:
    scale = min(width / im.width, height / im.height)
    new = (max(1, round(im.width * scale)), max(1, round(im.height * scale)))
    fitted = staged_resize(im, new[0], new[1])
    return fitted, ((width - new[0]) // 2, (height - new[1]) // 2)


def _edge_colour(im: Image.Image) -> tuple[int, int, int]:
    """Mean of the border ring — the least-wrong bed colour for a contained image."""
    a = np.asarray(im.reduce(8), dtype=np.float32)
    ring = np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]], axis=0)
    return tuple(int(v) for v in ring.mean(axis=0))


def _compose_frame(im: Image.Image, opts: ComposeOptions) -> Image.Image:
    width, height = opts.width, opts.height
    mode = opts.mode.lower()
    if mode not in MODES:
        raise ValueError(f"unknown mode {opts.mode!r}; pick one of {', '.join(MODES)}")

    if mode == "cover":
        return _cover(im, width, height, opts.anchor)

    if mode == "stretch":
        return im.resize((width, height), Image.LANCZOS)

    bed_colour = _edge_colour(im)
    canvas = Image.new("RGB", (width, height), bed_colour)
    if mode == "blur":
        blurred = _cover(im, width, height, opts.anchor).filter(ImageFilter.GaussianBlur(48))
        blurred = blurred.point(lambda v: int(v * 0.72))  # keep the subject readable
        canvas.paste(blurred, (0, 0))

    contained, offset = _contain(im, width, height)
    canvas.paste(contained, offset)
    return canvas


def _grade(im: Image.Image, opts: ComposeOptions, scale: float) -> Image.Image:
    if not opts.grade:
        return im

    if scale > 1.05:
        # Gentle on purpose. An 80%-unsharp plus local contrast on a 1.9x enlargement is
        # what "looks sharp or something" means: halos on the lattice edges and crunchy
        # grain in flat sky. The staged resize already carries the detail; this only
        # restores the bite the resampler removes.
        # A single gentle unsharp. Local contrast was removed: at this enlargement it
        # raised the noise floor in flat areas as much as it raised real edges.
        im = im.filter(ImageFilter.UnsharpMask(radius=0.6, percent=16, threshold=5))

    a = np.asarray(im).astype(np.float32)
    h, w = a.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w]

    if opts.sky_falloff > 0:
        strength = float(np.clip(opts.sky_falloff, 0.0, 0.9))
        sky = np.clip((0.70 - yy / h) / 0.70, 0, 1) ** 1.35
        a *= (1.0 - strength * sky)[:, :, None]
        a[:, :, 2] += 33.0 * strength * sky  # a breath of blue, so it reads navy not grey
        a[:, :, 1] -= 4.8 * strength * sky

    if opts.grain > 0:
        # Off by default. It was meant to hide banding in flat gradients, but on a dark
        # photograph (walls, sky, sea) it reads as sensor noise — the thing it looks like.
        rng = np.random.default_rng(20261016)
        a += rng.normal(0.0, float(opts.grain), (h, w, 1)).astype(np.float32)

    cx, cy = (w - 1) / 2, (h - 1) / 2
    radius = np.sqrt(((xx - cx) / cx) ** 2 + ((yy - cy) / cy) ** 2) / np.sqrt(2)
    a *= (1.0 - 0.10 * np.clip(radius, 0, 1) ** 2)[:, :, None]

    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8), "RGB")


def _stamp_mark(im: Image.Image, opts: ComposeOptions) -> Image.Image:
    if opts.mark is None:
        return im
    corner = opts.mark_corner.lower()
    if corner not in CORNERS:
        raise ValueError(f"unknown mark corner {opts.mark_corner!r}; pick {', '.join(CORNERS)}")

    with Image.open(opts.mark) as handle:
        handle.load()
        mark = handle.convert("RGBA")
    box = mark.getbbox()
    if box is None:
        raise ValueError(f"the mark is fully transparent: {opts.mark}")
    mark = mark.crop(box)  # drop the SVG rasteriser's empty padding

    height = max(1, int(opts.mark_height))
    mark = mark.resize((max(1, round(mark.width * height / mark.height)), height), Image.LANCZOS)

    a = np.asarray(mark).astype(np.float32)
    if opts.mark_tint:
        tint = opts.mark_tint.lstrip("#")
        r, g, b = (int(tint[i : i + 2], 16) for i in (0, 2, 4))
        a[:, :, 0], a[:, :, 1], a[:, :, 2] = r, g, b
    a[:, :, 3] *= float(np.clip(opts.mark_opacity, 0.0, 1.0))
    mark = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8), "RGBA")

    m = int(opts.mark_margin)
    x = im.width - mark.width - m if corner in ("br", "tr") else m
    y = im.height - mark.height - m if corner in ("br", "bl") else m
    im.paste(mark, (max(0, x), max(0, y)), mark)
    opts.report["mark"] = {"path": str(opts.mark), "corner": corner, "size": list(mark.size)}
    return im


def compose(src: Path, out: Path, opts: ComposeOptions) -> Path:
    """Write the wallpaper. Returns ``out``; ``opts.report`` carries what was done."""
    if opts.width <= 0 or opts.height <= 0:
        raise ValueError("target width/height must be positive")

    global _HIRES
    _HIRES = str(getattr(opts, "hires", "off")).lower() == "sr"
    im = _open_rgb(Path(src))
    opts.report.update({"source": str(src), "source_size": list(im.size)})

    scale = max(opts.width / im.width, opts.height / im.height)
    frame = _compose_frame(im, opts)
    frame = _grade(frame, opts, scale)
    frame = _stamp_mark(frame, opts)

    out = Path(out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    suffix = out.suffix.lower()
    if suffix in (".jpg", ".jpeg"):
        frame.save(out, "JPEG", quality=opts.jpeg_quality, subsampling=0)
    else:
        frame.save(out, "PNG", optimize=True)

    opts.report.update(
        {
            "mode": opts.mode,
            "scale_report": f"{im.width}x{im.height} -> {opts.width}x{opts.height} "
            f"({scale:.2f}x)",
            "scale": round(scale, 3),
            "grade": bool(opts.grade),
            "sky_falloff": opts.sky_falloff,
            "size": list(frame.size),
            "out": str(out),
        }
    )
    return out


__all__ = ["ANCHORS", "CORNERS", "MODES", "ComposeOptions", "compose"]
