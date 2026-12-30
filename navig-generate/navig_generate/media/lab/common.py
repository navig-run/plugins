"""Shared plumbing for the Image Lab: images in/out, Lab colour, region digests.

``processing`` owns the generic Pillow helpers (open/save/hex/alpha); this module adds
what the lab features need on top — unique output names, CIE Lab maths in plain numpy
(no new dependency), and a digest of a whole image or of one region, which is how the
removal proof checks that nothing outside the mask changed.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Sequence

from PIL import Image, ImageOps

try:
    import numpy as np
except ImportError:  # pragma: no cover - numpy arrives via the plugin's beats/wallpaper extras
    np = None  # type: ignore[assignment]


class LabError(RuntimeError):
    """A lab command could not do its job; the message says why."""


def open_rgb(src: Path | str) -> Image.Image:
    """Open an image upright (EXIF orientation applied), loaded, in ``RGB`` or ``RGBA``.

    Every lab step filters, blends or does Lab maths on the pixels, and Pillow refuses most
    of that on palette (``P``), ``LA``, 16-bit or CMYK images — an 8-bit PNG or a GIF would
    crash halfway through. So the mode is normalised once, here: ``RGBA`` when the file has
    any transparency (it is kept), ``RGB`` otherwise. A file that is not an image becomes a
    ``LabError`` naming it, not a Pillow traceback.
    """
    if np is None:
        raise LabError("numpy required for image analysis: pip install numpy")
    from PIL import UnidentifiedImageError  # noqa: PLC0415

    try:
        with Image.open(src) as im:
            im.load()
            upright = ImageOps.exif_transpose(im)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise LabError(f"not an image this can read: {Path(src).name} ({exc})") from exc
    if upright.mode in ("RGB", "RGBA"):
        return upright.copy()
    if upright.mode.startswith("I") or upright.mode == "F":
        # 16-bit / 32-bit greyscale: Pillow's convert("RGB") CLIPS at 255 rather than scaling,
        # so a 16-bit scan came out almost white. Scale the real range to 8 bits.
        wide = np.asarray(upright, dtype="float64")
        top = 65535.0 if upright.mode.startswith("I;16") or (upright.mode == "I" and wide.max() > 255) else 255.0
        if upright.mode == "F":
            top = 1.0 if wide.max() <= 1.0 else 255.0
        return Image.fromarray(np.clip(np.rint(wide * (255.0 / top)), 0, 255).astype("uint8"), "L").convert("RGB")
    transparent = upright.mode in ("LA", "PA") or "transparency" in upright.info
    return upright.convert("RGBA" if transparent else "RGB")


def upload_copy(img: Image.Image, folder: Path | str, name: str = "upload.png") -> Path:
    """The upright image as a PNG file to hand a provider.

    A provider reads the FILE, and a phone photo stores its rotation as an EXIF tag the
    file's pixels do not follow; every mask and every proof here is built on the upright
    image (``open_rgb``). Uploading the original would put the mask on the wrong pixels,
    so what a provider receives is always this copy.
    """
    path = Path(folder) / name
    img.save(path, format="PNG")
    return path


# The gpt-image edit canvases. With no size asked for, the model answers on one of these, so a
# 4:3 photo came back 3:2 and was stretched back — the inpainted area slid off its mask.
EDIT_CANVASES = ((1024, 1024), (1536, 1024), (1024, 1536))


class Canvas:
    """A picture placed, unstretched, on the closest edit canvas — and the way back.

    ``place`` letterboxes (scale to fit, centred, padding around); ``take`` crops that same
    box out of the provider's answer and scales it to the source size. Same shape both ways,
    so nothing is stretched and every mask stays on the pixels it was drawn on.
    """

    def __init__(self, size: tuple[int, int]):
        import math  # noqa: PLC0415

        w, h = size
        self.source = (w, h)
        self.size = min(EDIT_CANVASES, key=lambda c: abs(math.log((c[0] / c[1]) / (w / h))))
        cw, ch = self.size
        scale = min(cw / w, ch / h)
        nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
        x0, y0 = (cw - nw) // 2, (ch - nh) // 2
        self.box = (x0, y0, x0 + nw, y0 + nh)

    def place(self, img: Image.Image, fill: Any = 0) -> Image.Image:
        x0, y0, x1, y1 = self.box
        out = Image.new(img.mode, self.size, fill)
        out.paste(img.resize((x1 - x0, y1 - y0), Image.Resampling.LANCZOS), (x0, y0))
        return out

    def take(self, made: Image.Image, notes: list[str] | None = None) -> Image.Image:
        """The provider's answer, back on the source frame (never stretched)."""
        if made.size != self.size:
            mw, mh = made.size
            cw, ch = self.size
            if abs(mw / mh - cw / ch) > 0.02 * (cw / ch):
                # Not the canvas it was sent on: cover-fit rather than squash it.
                if notes is not None:
                    notes.append(f"the provider answered {mw}×{mh} for a {cw}×{ch} canvas — "
                                 "centre-cropped to fit, check the alignment")
                made = ImageOps.fit(made, self.size, Image.Resampling.LANCZOS)
            else:
                made = made.resize(self.size, Image.Resampling.LANCZOS)
        return made.crop(self.box).resize(self.source, Image.Resampling.LANCZOS)


def has_cutout(img: Image.Image) -> bool:
    """True when an RGBA result really separates a subject: some clear and some solid alpha.

    Exact (0, 255) extremes are not required — a provider's matte may never reach either
    end — only a usable split.
    """
    if img.mode != "RGBA":
        return False
    lo, hi = img.getchannel("A").getextrema()
    return lo <= 16 and hi >= 240


def provider_name(result: Any, default: str) -> str:
    """The provider that actually produced ``result`` (a ``GeneratedImage``), for provenance."""
    p = getattr(result, "provider", None)
    return str(getattr(p, "value", p) or default)


def load(src: Path | str) -> tuple[Image.Image, "np.ndarray"]:
    """(oriented image, its pixels as an ``(H, W, 3)`` uint8 RGB array)."""
    img = open_rgb(src)
    return img, np.asarray(img.convert("RGB"), dtype="uint8")


def save(img: Image.Image, dst: Path | str) -> str:
    from .. import processing  # noqa: PLC0415 - Pillow state is checked there

    processing._require()
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.suffix:
        dst = dst.with_suffix(".png")
    img.save(dst)
    return str(dst)


def out_name(src: Path | str, out_dir: Path | str | None, label: str, ext: str = ".png") -> Path:
    """``<stem>.<label><ext>`` beside the source (or in ``out_dir``), never an existing file."""
    s = Path(src)
    d = Path(out_dir) if out_dir else s.parent
    d.mkdir(parents=True, exist_ok=True)
    stem = "".join(c if (c.isalnum() or c in "-_") else "_" for c in s.stem).strip("_") or "image"
    for i in range(1, 1001):
        cand = d / f"{stem}.{label}{ext}" if i == 1 else d / f"{stem}.{label}-{i}{ext}"
        if not cand.exists():
            return cand
    raise LabError(f"could not find a free output name in {d}")



# --------------------------------------------------------------------------- #
# providers (the cloud features run one coroutine from a synchronous CLI)
# --------------------------------------------------------------------------- #
def run_async(coro: Any) -> Any:
    """Drive one provider coroutine from the sync CLI.

    Inside an event loop (the gateway ever routed here) it must raise instead of
    ``asyncio.run`` blowing up with "cannot be called from a running event loop".
    """
    import asyncio  # noqa: PLC0415

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    raise LabError("this runs provider calls from a synchronous command and cannot run "
                   "inside a running event loop")


def image_bytes(result: Any) -> bytes:
    """Bytes of a ``GeneratedImage``: base64 body, else the URL, else its local file."""
    import base64  # noqa: PLC0415

    if getattr(result, "b64_data", None):
        return base64.b64decode(result.b64_data)
    url = getattr(result, "url", None)
    if url:
        import httpx  # noqa: PLC0415

        resp = httpx.get(url, timeout=180, follow_redirects=True)  # noqa: S310 - provider URL from the SDK
        resp.raise_for_status()
        return resp.content
    local = getattr(result, "local_path", None)
    if local and Path(local).is_file():
        return Path(local).read_bytes()
    raise LabError("the provider returned no image data (no body, no URL, no file)")


def open_bytes(data: Any, name: str = "generated.png") -> Image.Image:
    """Decode provider bytes (or the provider result carrying them) into a detached image.

    Every lab module hands over the ``GeneratedImage``-shaped result directly; the format
    comes from the bytes, not the name.
    """
    import io  # noqa: PLC0415

    if not isinstance(data, (bytes, bytearray)):
        data = image_bytes(data)

    with Image.open(io.BytesIO(data)) as im:
        im.load()
    with Image.open(io.BytesIO(data)) as im:
        return ImageOps.exif_transpose(im).copy()


def generate_image(*, prompt: str, provider: str | None = None, size: str | None = None,
                   n: int = 1, allow_cloud: bool, reference_images: list[Path] | None = None,
                   kontext_model: str | None = None) -> list[Any]:
    """Provider images for ``prompt``; ``allow_cloud`` gates every call (billed, uploaded)."""
    if not allow_cloud:
        raise LabError("generating images uses a cloud provider (billed) — allow cloud processing")
    from ...tools.image_generation import ImageGenerationConfig, ImageGenerator  # noqa: PLC0415

    gen = ImageGenerator(ImageGenerationConfig.from_env())
    if kontext_model:
        gen.config.kontext_model = kontext_model
    if provider:
        from ...tools.image_generation import ImageProvider  # noqa: PLC0415

        try:
            gen.config.provider = ImageProvider(provider)
        except ValueError as exc:
            valid = ", ".join(p.value for p in ImageProvider)
            raise LabError(f"unknown provider {provider!r} — one of: {valid}") from exc

    async def go():
        try:
            return await gen.generate(prompt, provider=gen.config.provider, size=size, n=n,
                                      reference_images=[str(p) for p in (reference_images or [])] or None)
        finally:
            await gen.close()

    try:
        return run_async(go())
    except LabError:
        raise
    except Exception as exc:  # noqa: BLE001 - provider/quota/auth errors get one honest line
        raise LabError(f"image generation failed: {exc}") from exc


def ingest_output(path: Path, *, provider: str, prompt: str, model: str | None = None) -> bool:
    """Record a generated file in the media store so ``list``/``keep``/``reject`` see it.

    A store failure never loses the image: it is already written, so it warns by returning
    ``False`` instead of failing the command.
    """
    try:
        from ...media import generation_service as service  # noqa: PLC0415

        service.ingest([str(path)], provider=provider, model=model, prompt=prompt)
        return True
    except Exception as exc:  # noqa: BLE001 - database/library problems must not lose the file
        import logging  # noqa: PLC0415

        logging.getLogger(__name__).warning("could not record %s in the media store: %s", path.name, exc)
        return False

# --------------------------------------------------------------------------- #
# colour
# --------------------------------------------------------------------------- #
def rgb_to_lab(rgb: "np.ndarray") -> "np.ndarray":
    """sRGB (0-255, …, 3) → CIE L*a*b* (D65). Vectorised numpy, no cms backend."""
    if np is None:
        raise LabError("numpy required: pip install numpy")
    x = rgb.astype("float64") / 255.0
    lin = np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)
    m = np.array([[0.4124564, 0.3575761, 0.1804375],
                  [0.2126729, 0.7151522, 0.0721750],
                  [0.0193339, 0.1191920, 0.9503041]])
    xyz = lin @ m.T
    wp = np.array([0.95047, 1.0, 1.08883])
    t = xyz / wp
    delta = 6.0 / 29.0
    f = np.where(t > delta ** 3, np.cbrt(t), t / (3 * delta ** 2) + 4.0 / 29.0)
    L = 116 * f[..., 1] - 16
    a = 500 * (f[..., 0] - f[..., 1])
    b = 200 * (f[..., 1] - f[..., 2])
    return np.stack([L, a, b], axis=-1)


def delta_e(a: Sequence[float], b: Sequence[float]) -> float:
    """ΔE76 between two Lab colours."""
    return float(np.sqrt(np.sum((np.asarray(a, "float64") - np.asarray(b, "float64")) ** 2)))


def mean_de(lab_image: "np.ndarray", lab_palette: "np.ndarray") -> float:
    """Smallest ΔE of each image pixel to its nearest palette colour, averaged.

    Interpreted as "how far this image sits from the wanted palette" (0 = already in it).
    """
    if lab_image.size == 0 or lab_palette.size == 0:
        raise LabError("no pixels or no palette colours to compare")
    sample = lab_image.reshape(-1, 3)
    if sample.shape[0] > 20000:  # bound the compare: an even 20k-pixel sample is enough for a mean
        idx = np.linspace(0, sample.shape[0] - 1, 20000).astype(int)
        sample = sample[idx]
    d = np.sqrt(((sample[:, None, :] - lab_palette[None, :, :]) ** 2).sum(-1))
    return float(np.mean(d.min(axis=1)))


# --------------------------------------------------------------------------- #
# digests — the removal proof
# --------------------------------------------------------------------------- #
def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_image(img: Image.Image, box: tuple[int, int, int, int] | None = None) -> str:
    """SHA-256 of the raw pixels of ``img`` (or just ``box`` in it) — byte-exact proof."""
    if box is not None:
        img = img.crop(box)
    return digest(img.tobytes())


def digest_outside(img: Image.Image, mask: Image.Image) -> str:
    """SHA-256 of every pixel the mask does NOT cover — the unchanged-region proof.

    White in ``mask`` = allowed to change; every other pixel (all of its channels) goes into
    the digest. Pixels and mask are indexed per PIXEL, so an RGB image and a one-byte-per-pixel
    mask line up (the earlier byte-wise zip paired the 4 channel bytes against mask bytes).
    """
    if mask.size != img.size:
        raise LabError(f"mask is {mask.size[0]}×{mask.size[1]}, image is {img.size[0]}×{img.size[1]}")
    outside = np.asarray(mask.convert("L"), dtype="uint8") <= 127
    pixels = np.asarray(img.convert("RGB"), dtype="uint8")
    return digest(np.ascontiguousarray(pixels[outside]).tobytes())


# --------------------------------------------------------------------------- #
# edge compositing — the subject's rim without the old background in it
# --------------------------------------------------------------------------- #
_TILE = 64   # edge-composite work tile (px); see edge_composite


def _box(a: "np.ndarray", r: int) -> "np.ndarray":
    """Zero-padded box sum of radius ``r`` over the first two axes (cumulative sums, O(N))."""
    k = 2 * r + 1
    pad = [(0, 0)] * a.ndim
    pad[0] = (r + 1, r)
    c = np.cumsum(np.pad(a, pad), axis=0, dtype="float32")
    a = c[k:] - c[:-k]
    pad[0], pad[1] = (0, 0), (r + 1, r)
    c = np.cumsum(np.pad(a, pad), axis=1, dtype="float32")
    return c[:, k:] - c[:, :-k]


def _spread(rgb: "np.ndarray", where: "np.ndarray", r: int) -> "np.ndarray":
    """Each pixel's local mean colour over the pixels in ``where`` (normalised 3×box ≈ Gaussian)."""
    num = rgb * where[..., None]
    den = where.astype("float32")
    for _ in range(3):
        num, den = _box(num, r), _box(den, r)
    with np.errstate(invalid="ignore", divide="ignore"):
        out = num / den[..., None]
    return np.where(den[..., None] > 1e-6, out, rgb)


def edge_composite(src: "np.ndarray", alpha: "np.ndarray", back: "np.ndarray", *, feather: float,
                   keep: "np.ndarray") -> "np.ndarray":
    """Put the subject of ``src`` (matte ``alpha``) over ``back`` without a halo of the old backdrop.

    A soft edge pixel in the source is ``a·F + (1-a)·B_old``. Pasting it as-is drags the old
    background into the new picture (measured: a green-screen fringe around a subject moved
    onto blue). So each edge pixel is un-mixed — ``F = (src - (1-a)·B_old) / a``, with
    ``B_old`` the local mean of the pure-background pixels around it — and where the matte is
    nearly clear (the feather reaches past the silhouette) the subject's own nearby colour is
    used. Pixels in ``keep`` are the source's exact bytes (the identity proofs rely on that).
    """
    from PIL import ImageFilter  # noqa: PLC0415

    rim_full = np.asarray(Image.fromarray(alpha.astype("uint8"), "L").filter(ImageFilter.GaussianBlur(feather)),
                          dtype="uint8")
    out = back.astype("uint8").copy()
    # Only the band where the result is a blend needs the un-mix; elsewhere it is plain
    # background (rim 0) or the kept source. The band is a thin rim, so it is worked in
    # small tiles that touch it, each padded by the filters' reach ``m`` — a window over the
    # subject's whole bounding box spent most of its time on the solid interior (measured on
    # a 12 MP frame: 7.6 s → under 1 s). Only each tile's own cells are written back, and
    # the padding covers every pixel the box filters read, so the result is the same.
    band = (rim_full > 0) & ~keep
    if band.any():
        m = 3 * 6 + int(feather * 3) + 2
        h, w = alpha.shape
        ty, tx = -(-h // _TILE), -(-w // _TILE)
        padded = np.zeros((ty * _TILE, tx * _TILE), bool)
        padded[:h, :w] = band
        hit = padded.reshape(ty, _TILE, tx, _TILE).any(axis=(1, 3))
        for iy, ix in zip(*np.nonzero(hit)):
            y0, x0 = iy * _TILE, ix * _TILE
            y1, x1 = min(h, y0 + _TILE), min(w, x0 + _TILE)
            py0, px0 = max(0, y0 - m), max(0, x0 - m)
            py1, px1 = min(h, y1 + m), min(w, x1 + m)
            win = (slice(py0, py1), slice(px0, px1))
            blended = _edge_blend(src[win], alpha[win], back[win], rim_full[win])
            out[y0:y1, x0:x1] = blended[y0 - py0:y1 - py0, x0 - px0:x1 - px0]
    out[keep] = src[keep]
    return out


def _edge_blend(src: "np.ndarray", alpha: "np.ndarray", back: "np.ndarray", rim8: "np.ndarray") -> "np.ndarray":
    s = src.astype("float32")
    a = alpha.astype("float32") / 255.0
    old_back = _spread(s, a < 0.05, 6)
    inside = _spread(s, a > 0.95, 3)
    with np.errstate(invalid="ignore", divide="ignore"):
        unmixed = (s - (1.0 - a[..., None]) * old_back) / np.maximum(a, 0.05)[..., None]
    unmixed = np.clip(np.nan_to_num(unmixed), 0, 255)
    # trust the un-mix in proportion to how much subject the pixel holds
    w = np.clip((a - 0.05) / 0.3, 0.0, 1.0)[..., None]
    fg = np.where(a[..., None] > 0.95, s, w * unmixed + (1.0 - w) * inside)
    rim = rim8.astype("float32")[..., None] / 255.0
    out = rim * fg + (1.0 - rim) * back.astype("float32")
    return np.clip(np.rint(out), 0, 255).astype("uint8")


# --------------------------------------------------------------------------- #
# optional faces (cv2 is not a declared dependency — used only when present)
# --------------------------------------------------------------------------- #
def face_boxes(img: Image.Image) -> list[tuple[float, float, float, float]] | None:
    """Face boxes in image pixels, ``None`` when no detector is available here.

    Uses navig-explore's face engine (YuNet from the OpenCV Zoo, pinned by filename, one
    self-fetch into ``~/.navig/cache/models/opencv-zoo``) when that plugin is installed —
    it is the detector this repo already trusts. OpenCV 5 ships no Haar cascades, so there
    is nothing local to fall back on; ``None`` means "crop on salience", which the caller
    reports as its own fact.

    ``try_rotations=False`` keeps the boxes in the upright frame: mapping a rotated frame
    back would be more geometry than a crop centre is worth, and EXIF orientation is
    already applied by :func:`load`.
    """
    try:
        import cv2  # noqa: PLC0415
        import numpy as np  # noqa: PLC0415
        from navig_explore.vision import faces as fx  # noqa: PLC0415 - optional sibling plugin
    except Exception:  # noqa: BLE001 - not installed, or its imports failed; not a crop failure
        return None
    try:
        engine = fx.get_engine()
        bgr = cv2.cvtColor(np.asarray(img.convert("RGB")), cv2.COLOR_RGB2BGR)
        longest = max(bgr.shape[:2])
        scale = (fx.DETECT_MAXDIM / longest) if longest > fx.DETECT_MAXDIM else 1.0
        _rot, rows, _work = engine.detect(bgr, try_rotations=False)
        out = []
        for row in rows:
            x, y, w, h = (float(v) / scale for v in row[:4])
            out.append((x, y, w, h))
        return out
    except Exception:  # noqa: BLE001 - model fetch offline, engine build failed, no face API
        return None


def to_dict(obj: Any) -> Any:
    """``asdict``-style conversion for dataclasses with Image/Path fields."""
    from dataclasses import asdict, is_dataclass  # noqa: PLC0415

    if is_dataclass(obj):
        return {k: (str(v) if isinstance(v, Path) else to_dict(v)) for k, v in asdict(obj).items()}
    if isinstance(obj, dict):
        return {k: to_dict(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_dict(v) for v in obj]
    return obj
