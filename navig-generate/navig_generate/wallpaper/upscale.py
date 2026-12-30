"""Enlarge in linear light with a non-ringing kernel — the aliasing fix.

A 1 px lattice line enlarged 1.68x in sRGB with Lanczos overshoots at the edges: the line
gets stair-steps and a halo, which reads as "crisp"/crunchy rather than sharp. Two causes,
two fixes:

  * sRGB is not linear, so blending 8-bit values across a high-contrast edge lands on the
    wrong luminance and exaggerates the overshoot. Resample in linear light and convert
    back.
  * Lanczos rings (negative lobes). For an *enlargement* of fine line work, bicubic
    (a = -0.5) keeps the edge smooth without the halo. Lanczos stays for downscales, where
    its sharpness helps and the aliasing argument reverses.

The sharpen that follows is deliberately small: the point is to stop the pipeline adding
crispness of its own.
"""

from __future__ import annotations

import numpy as np
from PIL import Image, ImageFilter

MAX_STEP = 1.5  # per-step enlargement ceiling

_SRGB_TO_LINEAR = np.linspace(0.0, 1.0, 256, dtype=np.float32) ** 2.2


def _to_linear(im: Image.Image) -> Image.Image:
    arr = np.asarray(im.convert("RGB"), dtype=np.uint8)
    lin = (_SRGB_TO_LINEAR[arr] * 255.0).astype(np.uint8)
    return Image.fromarray(lin, "RGB")


def _from_linear(im: Image.Image) -> Image.Image:
    arr = np.asarray(im.convert("RGB"), dtype=np.float32) / 255.0
    return Image.fromarray(
        (np.power(np.clip(arr, 0.0, 1.0), 1.0 / 2.2) * 255.0).astype(np.uint8), "RGB"
    )


def _enlarge(im: Image.Image, size: tuple[int, int]) -> Image.Image:
    return _from_linear(_to_linear(im).resize(size, Image.Resampling.BICUBIC))


def staged_resize(im: Image.Image, width: int, height: int) -> Image.Image:
    """Enlarge in <=1.5x steps in linear light; shrink in one Lanczos pass."""
    cur_w, cur_h = im.size
    if width <= cur_w and height <= cur_h:
        return im.resize((width, height), Image.Resampling.LANCZOS)  # a downscale: one clean pass

    while cur_w * MAX_STEP < width or cur_h * MAX_STEP < height:
        next_w = min(width, round(cur_w * MAX_STEP))
        next_h = min(height, round(cur_h * MAX_STEP))
        if (next_w, next_h) == (cur_w, cur_h):
            break
        im = _enlarge(im, (next_w, next_h))
        cur_w, cur_h = im.size
    return _enlarge(im, (width, height))


def local_contrast(im: Image.Image, amount: float = 0.06, radius: int = 6) -> Image.Image:
    """Add back micro-contrast on luminance: out = L + (L - blur(L)) * amount."""
    a = np.asarray(im).astype(np.float32)
    # Rec. 709 luma, applied as a scalar adjustment so hues do not shift.
    luma = (0.2126 * a[:, :, 0] + 0.7152 * a[:, :, 1] + 0.0722 * a[:, :, 2])[:, :, None]
    blur = np.asarray(
        im.convert("L").filter(ImageFilter.GaussianBlur(radius)), dtype=np.float32
    )[:, :, None]
    delta = (luma - blur) * float(amount)
    return Image.fromarray(np.clip(a + delta, 0, 255).astype(np.uint8), "RGB")


__all__ = ["MAX_STEP", "local_contrast", "staged_resize"]
