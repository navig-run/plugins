"""Product-shot sets: one product, many backdrops, the product's own pixels protected.

Three steps per set:

1. cut the product out (Recraft remove-background, one call for the whole set);
2. per backdrop, run a masked edit whose mask is exactly that cut-out's background — the
   model is only allowed to paint behind the product;
3. paste the **original** product pixels back over the result (soft 3 px rim, un-mixed from the
   old backdrop so no fringe of it survives), and prove it:
   the digest of the product's core in the source and in the output must be equal.

A model that re-shapes a label or re-lights a logo is the classic failure of "generate a new
background" prompts; this way it cannot, and the proof says so per image.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageFilter

from .common import (Canvas, LabError, edge_composite, has_cutout, ingest_output, load, open_bytes, open_rgb,
                     out_name, provider_name, run_async, save, upload_copy)

RIM = 3


@dataclass
class ProductShot:
    prompt: str
    output: str
    product_identical: bool
    ingested: bool = False


@dataclass
class ProductSetResult:
    source: str
    shots: list[ProductShot]
    cutout: str
    notes: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)  # backdrops the provider did not deliver

    @property
    def ok(self) -> bool:
        return bool(self.shots) and not self.failed and all(s.product_identical for s in self.shots)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "ok": self.ok}


from dataclasses import asdict  # noqa: E402 - serialises the dataclass above


def _cutout(upright: Path, allow_cloud: bool) -> tuple[Image.Image, str]:
    """(RGBA product, provider) — one remove-background call for the whole set.

    ``upright`` is the EXIF-applied copy (``upload_copy``), so the cut-out comes back in
    the same frame the masks and the proof use.
    """
    if not allow_cloud:
        raise LabError("cutting out the product calls Recraft (billed) — allow cloud processing")
    from ...tools.image_generation import ImageGenerationConfig, ImageGenerator  # noqa: PLC0415

    gen = ImageGenerator(ImageGenerationConfig.from_env())

    async def go():
        try:
            return await gen.remove_background(str(upright))
        finally:
            await gen.close()

    try:
        made = run_async(go())
        img = open_bytes(made)
    except LabError:
        raise
    except Exception as exc:  # noqa: BLE001 - provider/quota/auth/download in one honest line
        raise LabError(f"the product cut-out failed: {exc}") from exc
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    if not has_cutout(img):
        raise LabError("the cut-out does not separate a product (no clear background, or nothing "
                       "solid) — no usable mask, nothing was generated")
    return img, provider_name(made, "recraft")


def _background_mask(cut: Image.Image, size: tuple[int, int]) -> Image.Image:
    """The edits-API mask: alpha 0 (replace) over the product's background."""
    alpha = cut.getchannel("A").resize(size, Image.Resampling.LANCZOS)
    bg = Image.eval(alpha, lambda v: 0 if v < 128 else 255)  # background → transparent
    # soften the boundary so the model can blend right up to the silhouette
    bg = bg.filter(ImageFilter.GaussianBlur(1))
    # RGBA white: alpha 0 (the background) marks what the edits API may repaint.
    white = Image.new("RGB", size, (255, 255, 255))
    return Image.merge("RGBA", (*white.split(), bg))


def product_set(src: Path | str, prompts: list[str], *, out_dir: Path | str | None = None,
                allow_cloud: bool = False, ingest: bool = True) -> ProductSetResult:
    prompts = [p.strip() for p in prompts if p and p.strip()]
    if not prompts:
        raise LabError("give at least one backdrop: \"--bg 'marble counter, morning light'\"")
    if not allow_cloud:
        raise LabError("product sets call the image providers (billed) — allow cloud processing")
    source = Path(src)
    img, _ = load(source)
    import tempfile  # noqa: PLC0415

    with tempfile.TemporaryDirectory(prefix="navig-set-") as td:
        return _product_set(source, img, prompts, Path(td), out_dir=out_dir, allow_cloud=allow_cloud,
                            ingest=ingest)


def _product_set(source: Path, img: Image.Image, prompts: list[str], td: Path, *,
                 out_dir: Path | str | None, allow_cloud: bool, ingest: bool) -> ProductSetResult:
    upright = upload_copy(img.convert("RGB"), td)  # the providers never see the rotated original
    cut, _cut_provider = _cutout(upright, allow_cloud)
    if cut.size != img.size:
        cut = cut.resize(img.size, Image.Resampling.LANCZOS)
    out_png = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out_png.paste(cut, (0, 0), cut)
    cut_file = out_name(source, out_dir, "cutout", ".png")
    save(out_png, cut_file)
    oai_mask = _background_mask(cut, img.size)
    src_rgb = np.asarray(img.convert("RGB"), dtype="uint8")
    alpha_core = cut.getchannel("A").point(lambda v: 255 if v > 200 else 0).filter(ImageFilter.MinFilter(5))
    core = np.asarray(alpha_core, dtype="uint8") > 127
    if not core.any():
        raise LabError("the cut-out has no solid product area (transparent product?) — nothing to protect")
    cut_alpha = np.asarray(cut.getchannel("A"), dtype="uint8")
    from ...tools.image_generation import ImageGenerationConfig, ImageGenerator  # noqa: PLC0415

    shots: list[ProductShot] = []
    mask_file = td / "bg-mask.png"
    # The edit goes on the provider's canvas, unstretched (padding opaque = kept), and each
    # answer is cropped back — a squashed backdrop put the product's rim on the wrong pixels.
    canvas = Canvas(img.size)
    canvas.place(oai_mask, fill=(255, 255, 255, 255)).save(mask_file)
    edit_upload = upload_copy(canvas.place(img.convert("RGB")), td, "edit-upload.png")
    canvas_notes: list[str] = []
    for i, prompt in enumerate(prompts, 1):
        gen = ImageGenerator(ImageGenerationConfig.from_env())

        async def go(p=prompt, g=gen):
            try:
                return await g.edit(str(edit_upload),
                                    f"Replace ONLY the background. New background: {p}. "
                                    "Keep the product, its position, its label and its "
                                    "lighting exactly as they are.", mask_path=str(mask_file))
            finally:
                await g.close()

        try:
            result = run_async(go())
            made = open_bytes(result)
        except Exception as exc:  # noqa: BLE001 - provider/download: re-raised when nothing is made yet
            if not shots:
                raise LabError(f"the backdrop edit failed: {exc}") from exc
            # Earlier shots are paid for and on disk: report them, do not lose them to an error.
            failed = prompts[i - 1:]
            res = ProductSetResult(str(source), shots, str(cut_file), failed=failed)
            res.notes.append(f"backdrop {i} ({prompt!r}) failed: {exc} — stopped; "
                             f"{len(shots)} of {len(prompts)} shot(s) made")
            res.notes.extend(dict.fromkeys(canvas_notes))
            return res
        made = canvas.take(made.convert("RGB"), canvas_notes)
        back = np.asarray(made.convert("RGB"), dtype="uint8")
        # The core is the source's exact bytes; the soft rim is un-mixed from the old backdrop
        # (pasting the source rim as-is left a fringe of the studio background around the product).
        final_img = Image.fromarray(edge_composite(src_rgb, cut_alpha, back, feather=RIM, keep=core), "RGB")
        dst = out_name(source, out_dir, f"set-{i}", ".png")
        save(final_img, dst)
        # The proof reads the FILE that was written, not the array it was made from.
        written = np.asarray(open_rgb(dst).convert("RGB"), dtype="uint8")
        identical = bool(np.array_equal(written[core], src_rgb[core]))
        # The backdrop came from the EDIT provider, so that is what the store records.
        shots.append(ProductShot(prompt, str(dst), identical,
                                 bool(ingest and ingest_output(dst, provider=provider_name(result, "unknown"),
                                                               prompt=prompt,
                                                               model=getattr(result, "model", None)))))
    res = ProductSetResult(str(source), shots, str(cut_file))
    res.notes.extend(dict.fromkeys(canvas_notes))
    if not res.ok:
        res.notes.append("a product digest did not match its source — inspect that shot before using it")
    return res
