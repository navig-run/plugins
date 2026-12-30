"""Object removal with proof: the model edits inside the mask, nothing else may change.

Provider edits (gpt-image with a mask) routinely touch regions they were not asked to —
a slightly different background gradient, a re-lit corner. So the result is **forced back**
to the original outside the mask: the final file's pixels beyond the masked region are the
source's own bytes, and a SHA-256 over that region on both files proves it. What the model
did outside before the forcing is still reported (``raw_changes_outside_pct``), because a
tool that hides it is not honest about what it was handed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageFilter

from .common import (Canvas, LabError, digest_outside, ingest_output, load, open_bytes, open_rgb,
                     out_name, provider_name, run_async, save, upload_copy)

FEATHER = 5  # px — the soft rim of the replaced area (outside it = original bytes)
GROW = 3     # px — push the replacement a little past the text/object edge


@dataclass
class RemoveResult:
    source: str
    output: str
    prompt: str
    outside_unchanged: bool
    raw_changes_outside_pct: float
    diff: str | None = None
    ingested: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


from dataclasses import asdict  # noqa: E402 - serialises the dataclass above


def _edit_mask(src: Image.Image, user_mask: Image.Image) -> Image.Image:
    """RGBA mask for the edits API: alpha 0 = 'replace here' (the user's white region)."""
    white = user_mask.convert("L").point(lambda v: 255 if v > 127 else 0)
    grown = white.filter(ImageFilter.MaxFilter(2 * GROW + 1))
    soft = grown.filter(ImageFilter.GaussianBlur(FEATHER))
    alpha = Image.eval(soft, lambda v: 255 - v)  # white → replace (alpha 0), rest opaque
    return Image.merge("RGBA", (*src.convert("RGB").split(), alpha))


def _replacement_area(user_mask: Image.Image, size: tuple[int, int]) -> Image.Image:
    """L mask, white where the final file is allowed to differ (grown + feathered)."""
    white = user_mask.convert("L").point(lambda v: 255 if v > 127 else 0).resize(size)
    grown = white.filter(ImageFilter.MaxFilter(2 * GROW + 1))
    return grown.filter(ImageFilter.GaussianBlur(FEATHER)).point(lambda v: 255 if v > 127 else 0)


def _read_mask(path: Path) -> Image.Image:
    """The mask as L, white = remove. Transparent pixels are unpainted, whatever their RGB.

    Strokes painted on a transparent layer often export with white (or any) colour under
    alpha 0; read as plain grey that is an all-white mask — the whole picture replaced.
    """
    m = open_rgb(path)
    if m.mode == "RGBA":
        lum = np.asarray(m.convert("L"), dtype="uint16")
        alpha = np.asarray(m.getchannel("A"), dtype="uint16")
        return Image.fromarray((lum * alpha // 255).astype("uint8"), "L")
    return m.convert("L")


def remove_object(src: Path | str, mask: Path | str, prompt: str, *, out_dir: Path | str | None = None,
                  allow_cloud: bool = False, ingest: bool = True) -> RemoveResult:
    if not allow_cloud:
        raise LabError("removing an object calls the image-edit provider (billed) — allow cloud processing")
    if not prompt.strip():
        raise LabError("say what should be there instead: --prompt 'empty pavement'")
    source = Path(src)
    mask_path = Path(mask)
    if not mask_path.is_file():
        raise LabError(f"mask not found: {mask_path}")
    img, src_rgb = load(source)
    # The mask is drawn on the picture as you SEE it — the same upright frame as the source.
    user_mask = _read_mask(mask_path)
    if user_mask.size != img.size:
        (mw, mh), (iw, ih) = user_mask.size, img.size
        if abs(mw / mh - iw / ih) > 0.02 * (iw / ih):
            # A different shape is not a smaller copy of the same frame — typically a mask
            # drawn on the file's un-rotated pixels. Stretched, it lands on the wrong object.
            raise LabError(f"the mask is {mw}×{mh} but the picture is {iw}×{ih} as you see it — "
                           "draw the mask on the upright picture (same shape)")
        user_mask = user_mask.resize(img.size, Image.Resampling.NEAREST)
    area = _replacement_area(user_mask, img.size)
    area_np = np.asarray(area, dtype="uint8")
    if not area_np.any():
        # Nothing to replace: the edit would be paid for and then forced back to the original.
        raise LabError("the mask has no white area — paint the object to remove in white on black")
    if area_np.all():
        # Nothing would stay the original: a paid regeneration of the whole frame, and a
        # "outside unchanged" proof over an empty region that proves nothing.
        raise LabError("the mask covers the whole picture — paint only the object to remove in white, "
                       "the rest black (or transparent)")
    oai_mask = _edit_mask(img.convert("RGB"), user_mask)

    import tempfile  # noqa: PLC0415

    from ...tools.image_generation import ImageGenerationConfig, ImageGenerator  # noqa: PLC0415

    with tempfile.TemporaryDirectory(prefix="navig-mask-") as td:
        mask_tmp = Path(td) / "edit-mask.png"
        # Sent on the edit canvas, unstretched: the mask's padding is opaque (kept), and the
        # answer is cropped back to the frame the mask was drawn on.
        canvas = Canvas(img.size)
        canvas.place(oai_mask, fill=(0, 0, 0, 255)).save(mask_tmp)
        upright = upload_copy(canvas.place(img.convert("RGB")), td)  # never the EXIF-rotated original
        gen = ImageGenerator(ImageGenerationConfig.from_env())

        async def go():
            try:
                return await gen.edit(str(upright), prompt.strip(), mask_path=str(mask_tmp))
            finally:
                await gen.close()

        try:
            made = run_async(go())
            raw = open_bytes(made)
        except LabError:
            raise
        except Exception as exc:  # noqa: BLE001 - provider/quota/download in one honest line
            raise LabError(f"the edit provider failed: {exc}") from exc
    notes: list[str] = []
    raw = canvas.take(raw.convert("RGB"), notes)
    raw_rgb = np.asarray(raw.convert("RGB"), dtype="uint8")
    area_np = np.asarray(area, dtype="uint8") > 127
    outside_change = ~area_np
    changed = (raw_rgb != src_rgb).any(axis=-1) & outside_change
    raw_pct = round(100.0 * changed.sum() / max(1, outside_change.sum()), 2)
    final = Image.fromarray(np.where(area_np[..., None], raw_rgb, src_rgb).astype("uint8"), "RGB")
    if img.mode == "RGBA":  # "outside = the original" includes its transparency (a cut-out stays one)
        final.putalpha(img.getchannel("A"))
    dst = out_name(source, out_dir, "cleaned", ".png")
    save(final, dst)
    # The proof reads the FILE that was written, not the array it was made from.
    before_digest = digest_outside(img.convert("RGB"), area)
    saved = open_rgb(dst)
    after_digest = digest_outside(saved, area)
    if img.mode == "RGBA":  # the proof covers the alpha channel too
        alpha_area = area.copy()
        before_digest += digest_outside(img.getchannel("A").convert("RGB"), alpha_area)
        after_digest += digest_outside(saved.convert("RGBA").getchannel("A").convert("RGB"), alpha_area)
    if before_digest != after_digest:
        notes.append("the untouched area does NOT match the original in the saved file — do not use it")
    if raw_pct > 1.0:
        notes.append(f"the provider had altered {raw_pct}% of the untouched area by itself — "
                     "it is restored from your original in the output")
    diff = None
    if raw_pct > 0:
        d = (np.abs(raw_rgb.astype("int16") - src_rgb.astype("int16")).sum(-1) * (outside_change | area_np))
        vis = np.zeros(img.size[::-1], dtype="uint8")
        vis[changed | area_np] = np.clip(d[changed | area_np] // 3, 0, 255).astype("uint8")
        diff = out_name(source, out_dir, "cleaned-diff", ".png")
        save(Image.fromarray(vis, "L"), diff)
    out = RemoveResult(str(source), str(dst), prompt.strip(), before_digest == after_digest,
                         raw_pct, str(diff) if diff else None)
    out.notes = notes
    out.ingested = bool(ingest and ingest_output(dst, provider=provider_name(made, "unknown"),
                                                 prompt=prompt.strip(), model=getattr(made, "model", None)))
    return out
