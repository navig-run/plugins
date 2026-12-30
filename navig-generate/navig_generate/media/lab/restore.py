"""Photo restoration: real super-resolution (Real-ESRGAN ONNX) + an honest detail map.

The upscaler is the one navig already uses for wallpapers (``wallpaper.sr``): the
4.9 MB ``realesr-general-x4v3.onnx`` model, tiled 192 px with overlap, lazily downloaded
from Hugging Face. This module adds what a restore needs around it:

* the model is **hash-pinned** — the bytes must be the file HF publishes for that URL;
* an *invented detail* map: the upscale's high-frequency energy compared with what the
  original actually had, per region, reported as a percentage of the image. Super-resolution
  invents texture it cannot know; saying where is the difference between upscaling and
  pretending.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from .common import LabError, load, out_name, save

# sha256 of https://huggingface.co/Heliosoph/realesrgan-onnx/resolve/main/realesr-general-x4v3.onnx
# = HF's own x-linked-etag for that URL, re-verified against a fresh download 2026-10-27.
MODEL_SHA256 = "09b757accd747d7e423c1d352b3e8f23e77cc5742d04bae958d4eb8082b76fa4"
SCALE = 4
MIN_SIDE = 8             # the tiled upscaler (wallpaper.sr) skips tiles smaller than this
MAX_SIDE = 900          # beyond this the CPU budget grows fast (measured: 640 px ≈ 4 s)
DETAIL_RATIO = 3.0       # an edge this much stronger than the original is "invented"
MIN_SOURCE_DETAIL = 1.5  # flat regions are skipped: blur-vs-sharp there means nothing


@dataclass
class RestoreResult:
    source: str
    output: str
    width: int
    height: int
    invented_pct: float
    heatmap: str | None = None
    model: str = "realesr-general-x4v3"
    seconds: float = 0.0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {**self.__dict__}


def _sha256_of(path: Path) -> str:
    import hashlib  # noqa: PLC0415

    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def ensure_model() -> Path:
    """The pinned model, downloading it if needed; raises when the bytes are not the pinned ones."""
    from ...wallpaper import sr  # noqa: PLC0415 - lazy: onnx only when restore runs

    path = sr.ensure_model()
    if path is None:
        raise LabError("the upscale model is not available (offline, or the download failed) — "
                       f"place {sr.MODEL_NAME} in {sr.models_dir()}")
    got = _sha256_of(path)
    if got != MODEL_SHA256:
        raise LabError(f"the upscale model at {path} does not match the pinned hash\n"
                       f"  expected {MODEL_SHA256}\n  found    {got}\n"
                       "  delete that file and re-run to fetch the published bytes again")
    return path


def _laplacian(a: np.ndarray) -> np.ndarray:
    """Absolute 3×3 Laplacian of a float array."""
    k = np.array([[0.0, 1.0, 0.0], [1.0, -4.0, 1.0], [0.0, 1.0, 0.0]])
    pads = np.pad(a, 1, mode="edge")
    out = np.zeros_like(a)
    for dy in range(3):
        for dx in range(3):
            if k[dy, dx]:
                out += k[dy, dx] * pads[dy: dy + a.shape[0], dx: dx + a.shape[1]]
    return np.abs(out)


def invented_detail(original: Image.Image, upscaled: Image.Image) -> tuple[np.ndarray, float]:
    """(boolean map at the original's size, pct of pixels) where the upscale added detail."""
    src = np.asarray(original.convert("L"), dtype="float64")
    # Compare at the ORIGINAL resolution: shrink the sharp result back so both describe
    # the same scene, then ask how much stronger the new detail is where the old had some.
    up_back = np.asarray(upscaled.convert("L").resize(original.size, Image.Resampling.BOX),
                         dtype="float64")
    d_src = _laplacian(src)
    d_up = _laplacian(up_back)
    strong = d_src > (np.median(d_src) + MIN_SOURCE_DETAIL)
    invented = strong & (d_up > DETAIL_RATIO * np.maximum(d_src, 1e-6))
    pct = float(100.0 * invented.sum() / invented.size)
    return invented, pct


def restore(src: Path | str, *, out_dir: Path | str | None = None, max_side: int = MAX_SIDE,
            heatmap: bool = True) -> RestoreResult:
    from ...wallpaper import sr  # noqa: PLC0415

    if not sr.available():
        raise LabError("onnxruntime is not installed — restore needs it (pip install onnxruntime)")
    from PIL import ImageFilter  # noqa: PLC0415

    # The image is checked before the model: a wrong path or an oversized picture must not
    # cost a model download (and its hash pass) first.
    path = Path(src)
    img = load(path)[0]
    if min(img.size) < MIN_SIDE:
        # The tiled upscaler skips any tile under 8 px, so this would come back empty and
        # be reported as a missing model.
        raise LabError(f"{img.width}×{img.height} is too small to upscale — "
                       f"the model needs at least {MIN_SIDE} px on each side")
    if img.width > max_side or img.height > max_side:
        raise LabError(f"{img.width}×{img.height} is larger than this local model handles well "
                       f"(up to {max_side} px on the long side) — resize it first")
    ensure_model()
    started = time.time()
    up = sr.upscale(img)
    if up is None:
        raise LabError("super-resolution did not produce an image (model missing? see ensure_model)")
    elapsed = time.time() - started
    invented, pct = invented_detail(img, up)
    notes = [f"{SCALE}× by Real-ESRGAN (general-x4v3), {elapsed:.1f} s on the CPU"]
    if img.mode == "RGBA":
        # The model sees RGB only; the cut-out's transparency is scaled alongside, not dropped.
        up = up.convert("RGBA")
        up.putalpha(img.getchannel("A").resize(up.size, Image.Resampling.LANCZOS))
        notes.append("transparency kept (scaled with a Lanczos filter; the model upscales colour only)")
    if pct > 25:
        notes.append(f"{pct:.0f}% of the image got detail the original did not have — "
                     "check the heatmap before printing")
    dst = out_name(path, out_dir, "restored", ".png")
    save(up, dst)
    heat = None
    if heatmap:
        base = img.convert("L").point(lambda v: int(v * 0.35)).convert("RGB")
        red = Image.new("RGB", img.size, (255, 64, 32))
        mask = Image.fromarray((invented * 255).astype("uint8"), "L").filter(ImageFilter.GaussianBlur(1))
        heat = out_name(path, out_dir, "restored-detail", ".png")
        save(Image.composite(red, base, mask), heat)
    return RestoreResult(str(path), str(dst), up.width, up.height, round(pct, 1),
                         heatmap=str(heat) if heat else None, seconds=round(elapsed, 1), notes=notes)
