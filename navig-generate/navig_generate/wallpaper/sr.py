"""In-process super-resolution for wallpapers — no external app, no cloud.

The providers cap a render at ~2K per side, so a 3440-wide wallpaper is always an
enlargement. Lanczos + sharpening fakes crispness and produces halos and crunchy grain;
that is what "looks sharp or something" means. This runs a small Real-ESRGAN model on ONNX
Runtime *inside navig* instead, then lets the compose step downsample the result — which is
what gives real edges rather than sharpened ones.

Deliberately optional and silent when absent:
  * `onnxruntime` is the only dependency (already needed by nothing else here);
  * the model is a 4.6 MB `.onnx` in ``~/.navig/models`` and is downloaded once, lazily;
  * if either is missing, `available()` is False and the caller falls back to the plain
    staged resize. A wallpaper must never fail because a model is not installed.

Tiling: the model is fully convolutional but memory grows with the tile, so it runs in
192 px tiles with a 16 px overlap; overlaps are averaged, which hides the seams.
"""

from __future__ import annotations

import os
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image

MODEL_NAME = "realesr-general-x4v3.onnx"
MODEL_URL = "https://huggingface.co/Heliosoph/realesrgan-onnx/resolve/main/" + MODEL_NAME
TILE = 192
OVERLAP = 16
FACTOR = 4

_SESSION = None
_LOAD_FAILED = False


def models_dir() -> Path:
    raw = os.environ.get("NAVIG_MODELS_DIR", "").strip()
    base = Path(raw).expanduser() if raw else Path.home() / ".navig" / "models"
    return base


def model_path() -> Path:
    return models_dir() / MODEL_NAME


def ensure_model(*, download: bool = True) -> Path | None:
    """The model file, downloading it once. None when it cannot be had."""
    path = model_path()
    if path.is_file() and path.stat().st_size > 1_000_000:
        return path
    if not download:
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        with urllib.request.urlopen(MODEL_URL, timeout=120) as resp, tmp.open("wb") as fh:
            while chunk := resp.read(1 << 20):
                fh.write(chunk)
        tmp.replace(path)
        return path
    except Exception:  # noqa: BLE001 — offline or a moved URL: fall back, never fail
        return None


def _session():
    global _SESSION, _LOAD_FAILED
    if _SESSION is not None or _LOAD_FAILED:
        return _SESSION
    try:
        import onnxruntime as ort  # noqa: PLC0415

        path = ensure_model()
        if path is None:
            _LOAD_FAILED = True
            return None
        providers = ["CPUExecutionProvider"]
        if "CUDAExecutionProvider" in ort.get_available_providers():
            providers.insert(0, "CUDAExecutionProvider")
        _SESSION = ort.InferenceSession(str(path), providers=providers)
    except Exception:  # noqa: BLE001
        _LOAD_FAILED = True
        _SESSION = None
    return _SESSION


def available() -> bool:
    """True when onnxruntime is importable and the model is (or can be) on disk."""
    try:
        import onnxruntime  # noqa: F401,PLC0415
    except Exception:  # noqa: BLE001
        return False
    return ensure_model() is not None


def upscale(im: Image.Image) -> Image.Image | None:
    """4x the image with the SR model, tiled. None when unavailable."""
    session = _session()
    if session is None:
        return None

    arr = np.asarray(im.convert("RGB"), dtype=np.float32) / 255.0
    h, w = arr.shape[:2]
    out = np.zeros((h * FACTOR, w * FACTOR, 3), dtype=np.float32)
    weight = np.zeros((h * FACTOR, w * FACTOR, 1), dtype=np.float32)

    step = TILE - 2 * OVERLAP
    name_in = session.get_inputs()[0].name
    for y in range(0, h, step):
        for x in range(0, w, step):
            y0, x0 = max(0, y - OVERLAP), max(0, x - OVERLAP)
            y1, x1 = min(h, y + TILE - OVERLAP), min(w, x + TILE - OVERLAP)
            if y1 - y0 < 8 or x1 - x0 < 8:
                continue
            tile = arr[y0:y1, x0:x1].transpose(2, 0, 1)[None, ...].astype(np.float32)
            try:
                sr = session.run(None, {name_in: tile})[0][0]
            except Exception:  # noqa: BLE001 — one bad tile must not lose the image
                return None
            sr = np.clip(sr, 0.0, 1.0).transpose(1, 2, 0)
            # feather the tile edges so the average hides the seam
            th, tw = sr.shape[:2]
            ramp_y = np.minimum(np.arange(th), th - 1 - np.arange(th))
            ramp_x = np.minimum(np.arange(tw), tw - 1 - np.arange(tw))
            mask = (np.clip(ramp_y / (OVERLAP * FACTOR * 0.5), 0, 1)[:, None]
                    * np.clip(ramp_x / (OVERLAP * FACTOR * 0.5), 0, 1)[None, :])
            mask = np.maximum(mask, 1e-3)[:, :, None]
            oy, ox = y0 * FACTOR, x0 * FACTOR
            out[oy:oy + th, ox:ox + tw] += sr * mask
            weight[oy:oy + th, ox:ox + tw] += mask

    if not weight.any():
        return None
    weight = np.maximum(weight, 1e-6)
    return Image.fromarray(
        (np.clip(out / weight, 0.0, 1.0) * 255.0).astype(np.uint8), "RGB"
    )


__all__ = ["FACTOR", "MODEL_NAME", "MODEL_URL", "available", "ensure_model", "model_path", "upscale"]
