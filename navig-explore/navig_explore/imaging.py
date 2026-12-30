"""Opening images, including the format the phone actually shoots.

iPhones default to HEIC. ``probe`` and ``explorer`` have listed ``.heic`` as an
image type all along, but nothing ever registered a decoder for it, so every
HEIC was *accepted* as a photo and then failed to open. Each pass failed in its
own quiet way:

* ``photos index`` counted it as undecodable — the same bucket as genuinely
  corrupt salvage, so a missing codec looked like data damage;
* ``photos faces`` decodes with OpenCV, got ``None``, and recorded the photo as
  having **no faces** — not an error, a wrong answer that nothing would revisit.

Measured on the 2026-10-23 iPhone pull: 969 HEIC files, every Live Photo among
them. One helper means every decode site gets the same answer.
"""
from __future__ import annotations

from pathlib import Path

HEIF_EXT = frozenset({".heic", ".heif", ".hif"})

_registered: bool | None = None


def register_heif() -> bool:
    """Teach Pillow to open HEIC/HEIF. Idempotent; False when pillow-heif is absent."""
    global _registered
    if _registered is None:
        try:
            import pillow_heif  # noqa: PLC0415

            pillow_heif.register_heif_opener()
            _registered = True
        except ImportError:
            _registered = False
    return _registered


def is_heif(path: str | Path) -> bool:
    return Path(str(path)).suffix.lower() in HEIF_EXT


def heif_unsupported(path: str | Path) -> bool:
    """True when this file can never decode here — say so, don't call it corrupt."""
    return is_heif(path) and not register_heif()


def read_bgr(path: str | Path):
    """A BGR uint8 array OpenCV-style, or ``None`` if the bytes truly do not decode.

    OpenCV first, because it is what the face and OCR passes were tuned on. When
    it cannot read the format, Pillow (with HEIF registered) takes over. OpenCV
    applies EXIF orientation by default, so the fallback does too — otherwise a
    portrait HEIC reaches the face detector lying on its side.
    """
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    try:
        buf = np.fromfile(str(path), dtype=np.uint8)
    except OSError:
        return None
    try:
        bgr = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    except cv2.error:  # raised, not None, for an emptied file — callers' workers must survive
        bgr = None
    if bgr is not None:
        return bgr
    if not register_heif() and is_heif(path):
        return None
    try:
        from PIL import Image, ImageOps  # noqa: PLC0415

        with Image.open(str(path)) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            return np.asarray(im)[:, :, ::-1].copy()
    except Exception:  # noqa: BLE001 - undecodable bytes are data, not an error
        return None
