"""Background swap: new scene behind, the subject's own pixels kept in front.

The subject is matted first (Recraft's background removal; a local solid-background
flood-fill when that key is missing and the backdrop is plain enough for it), then the new
background arrives either as a file you supply (no second call) or from a prompt through
the edit provider, and the subject is pasted back over it with a 2 px feathered rim, un-mixed from the old backdrop.

With ``match_light``, the subject's mean lightness is nudged toward the new background's
(±6 L*) so it sits in the scene; that is an aesthetic move, so with it on the "subject is
byte-identical" claim is replaced by how far it moved — never both.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageOps

from .common import (Canvas, LabError, edge_composite, has_cutout, ingest_output, load, open_bytes, open_rgb,
                     out_name, provider_name, rgb_to_lab, run_async, save, upload_copy)

FEATHER = 2
MAX_LIGHT_SHIFT = 6.0


@dataclass
class BgResult:
    source: str
    output: str
    background: str
    matte: str          # recraft · solid-local
    subject_identical: bool
    light_shift: float = 0.0
    ingested: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


from dataclasses import asdict  # noqa: E402 - serialises the dataclass above


def _matte(upright: Path, allow_cloud: bool) -> tuple[Image.Image, str, str | None]:
    """(RGBA subject, how it was cut out, why Recraft was not used) — Recraft when allowed,
    else a local solid fill. The reason is ``None`` when Recraft made the matte or was never asked.

    ``upright`` is the EXIF-applied copy (``upload_copy``): the matte must come back in the
    frame the composite is built in.
    """
    if not allow_cloud:
        cut, how = _matte_local(upright, error="cutting out the subject uses Recraft (billed) — "
                                                "allow cloud processing, or point it at a plain background")
        return cut, how, None
    from ...tools.image_generation import ImageGenerationConfig, ImageGenerator  # noqa: PLC0415

    try:
        gen = ImageGenerator(ImageGenerationConfig.from_env())

        async def go():
            try:
                return await gen.remove_background(str(upright))
            finally:
                await gen.close()

        made = run_async(go())
        cut = open_bytes(made)
        if cut.mode != "RGBA":
            cut = cut.convert("RGBA")
        if has_cutout(cut):
            return cut, provider_name(made, "recraft"), None
        reason = "the cut-out did not separate a subject"
    except Exception as exc:  # noqa: BLE001 - no key/quota: fall through to the local cut
        reason = " ".join(str(exc).split())[:200] or type(exc).__name__
    # Recraft failed or separated nothing: the local cut is used, and the caller is told why —
    # a silent fallback looked like Recraft had been skipped on purpose.
    cut, how = _matte_local(upright, recraft_reason=reason)
    return cut, how, reason


def _matte_local(src: Path, *, error: str | None = None, recraft_reason: str | None = None) -> tuple[Image.Image, str]:
    """Fallback cut-out for a plain backdrop; no provider involved."""
    from .. import processing  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    try:
        with tempfile.TemporaryDirectory(prefix="navig-cut-") as td:
            tmp = Path(td) / "cut.png"
            processing.remove_solid_bg(str(src), str(tmp), tolerance=32)
            out = Image.open(tmp)  # noqa: PLW1514
            out.load()
            return out.convert("RGBA"), "solid-local"
    except Exception as exc:  # noqa: BLE001 - backdrop is not solid either
        detail = f"the plain-background cut failed ({exc})"
        if recraft_reason:
            detail = f"Recraft: {recraft_reason}; {detail}"
        raise LabError((error + " — " if error else "could not cut the subject out: ") + detail) from exc


def _new_background(upright: Path, img: Image.Image, *, bg_image: Path | None, bg_prompt: str | None,
                    allow_cloud: bool, notes: list[str] | None = None) -> tuple[Image.Image, str, str | None]:
    """(background, what it is, the provider that made it — ``None`` for your own file)."""
    if bg_image is not None:
        back, _ = load(bg_image)
        if back.size != img.size:
            # Cover-fit: scaled to fill the frame and centre-cropped — a plain resize squashed
            # a 3:2 street scene onto a portrait.
            back = ImageOps.fit(back.convert("RGB"), img.size, Image.Resampling.LANCZOS)
        return back, str(bg_image), None
    if not bg_prompt:
        raise LabError("give a background: --bg file.jpg or --bg-prompt 'rainy Tokyo alley at night'")
    if not allow_cloud:
        raise LabError("a generated background calls the edit provider (billed) — allow cloud processing")
    from ...tools.image_generation import ImageGenerationConfig, ImageGenerator  # noqa: PLC0415

    gen = ImageGenerator(ImageGenerationConfig.from_env())
    # Sent on the edit canvas, unstretched, and cropped back: a squashed answer moved the
    # scene under a subject that is composited from the source's own pixels.
    canvas = Canvas(img.size)
    sent = upload_copy(canvas.place(img.convert("RGB")), upright.parent, "bg-edit.png")

    async def go():
        try:
            return await gen.edit(str(sent), f"Replace the background with: {bg_prompt.strip()}. "
                                                "Keep the subject exactly as it is.")
        finally:
            await gen.close()

    try:
        result = run_async(go())
        made = open_bytes(result)
    except LabError:
        raise
    except Exception as exc:  # noqa: BLE001 - provider/quota/download in one honest line
        raise LabError(f"the background edit failed: {exc}") from exc
    made = canvas.take(made.convert("RGB"), notes)
    return made, f"prompt: {bg_prompt.strip()}", provider_name(result, "unknown")


def bg_swap(src: Path | str, *, bg_image: Path | str | None = None, bg_prompt: str | None = None,
            match_light: bool = False, out_dir: Path | str | None = None, allow_cloud: bool = False,
            ingest: bool = True) -> BgResult:
    source = Path(src)
    if bg_image is not None and bg_prompt:
        raise LabError("give one background: --bg file.jpg OR --bg-prompt 'rainy alley' — not both")
    if bg_image is not None:
        bg_image = Path(bg_image)
        if not bg_image.is_file():
            raise LabError(f"background image not found: {bg_image}")
    if bg_image is None and not (bg_prompt and bg_prompt.strip()):
        # Checked before the matte: the Recraft cut-out is billed, and would be thrown away.
        raise LabError("give a background: --bg file.jpg or --bg-prompt 'rainy Tokyo alley at night'")
    if bg_prompt and not allow_cloud:
        raise LabError("a generated background calls the edit provider (billed) — allow cloud processing")
    img, _ = load(source)
    notes: list[str] = []
    import tempfile  # noqa: PLC0415

    with tempfile.TemporaryDirectory(prefix="navig-swap-") as td:
        upright = upload_copy(img.convert("RGB"), td)  # never the EXIF-rotated original file
        subject, matte, recraft_failed = _matte(upright, allow_cloud)
        if not has_cutout(subject):
            # Nothing (or everything) was cut away: the "swap" would be the new background
            # alone, or the source unchanged, written and ingested as a success. Stopped here,
            # before a generated background is paid for.
            why = f"; Recraft: {recraft_failed}" if recraft_failed else ""
            raise LabError("no subject could be separated from the background — the cut-out is "
                           f"{'empty' if subject.getchannel('A').getextrema()[1] < 240 else 'the whole frame'}"
                           f" ({matte}{why}). Use a photo with a distinct subject"
                           f"{'' if allow_cloud else ', or allow cloud processing for Recraft'}")
        if recraft_failed:
            notes.append(f"Recraft could not cut the subject out ({recraft_failed}) — used the local "
                         "plain-background cutter instead")
        try:
            back, how, back_provider = _new_background(upright, img, bg_image=bg_image, bg_prompt=bg_prompt,
                                                       allow_cloud=allow_cloud, notes=notes)
        except LabError as exc:
            if matte == "solid-local":
                raise
            # The Recraft cut-out is already paid for: keep it, so a re-run with --bg file.jpg
            # (or another provider) does not have to buy it again.
            kept = out_name(source, out_dir, "cutout", ".png")
            save(subject.resize(img.size, Image.Resampling.LANCZOS) if subject.size != img.size
                 else subject, kept)
            raise LabError(f"{exc} — the paid cut-out was kept: {kept}") from exc
    if subject.size != img.size:
        notes.append(f"the cut-out was {subject.width}×{subject.height}; resized to the source")
        subject = subject.resize(img.size, Image.Resampling.LANCZOS)
    alpha = subject.getchannel("A")
    shifted = 0.0
    # The subject in the final picture is the SOURCE's pixels under the cut-out's silhouette —
    # never the cut-out's own bytes: a provider re-encodes them (measured: a real Recraft
    # result differed from the source at every core pixel), and "your subject, unchanged"
    # has to be true by construction, as in product-set.
    subject_rgb = img.convert("RGB")
    if match_light:
        mask = np.asarray(alpha, dtype="uint8") > 200
        sa = np.asarray(subject_rgb, dtype="uint8")
        lab_s = rgb_to_lab(sa[mask]).mean(axis=0)
        back_px = np.asarray(back.convert("RGB"), dtype="uint8").reshape(-1, 3)
        lab_b = rgb_to_lab(back_px[:: max(1, back_px.shape[0] // 20000)]).mean(axis=0)
        shift = float(np.clip(lab_b[0] - lab_s[0], -MAX_LIGHT_SHIFT, MAX_LIGHT_SHIFT))
        lab = rgb_to_lab(np.asarray(subject_rgb, dtype="float64"))
        lab[..., 0] = np.clip(lab[..., 0] + shift, 0, 100)
        from .look import _lab_to_rgb  # noqa: PLC0415 - same Lab round-trip as look-check

        subject_rgb = _lab_to_rgb(lab)
        shifted = round(shift, 1)
        notes.append(f"subject lightness moved {shifted:+.1f} L* toward the new background — "
                     "it is no longer byte-identical (re-run without --match-light for that proof)")
    # A Gaussian-blurred alpha stays below 255 well inside the silhouette (measured on a real
    # Recraft matte: 253 at every core pixel), which would mix 2/255 of the background into
    # the subject. The solid interior is therefore SET, not blended — that is what the
    # identity check below holds the file to; the soft rim is un-mixed from the old backdrop.
    alpha_np = np.asarray(alpha, dtype="uint8")
    solid = alpha_np >= 240
    out_img = Image.fromarray(edge_composite(np.asarray(subject_rgb, dtype="uint8"), alpha_np,
                                             np.asarray(back.convert("RGB"), dtype="uint8"),
                                             feather=FEATHER, keep=solid), "RGB")
    dst = out_name(source, out_dir, "swapped", ".png")
    save(out_img, dst)
    identical = False
    if not match_light:
        # The proof region is exactly what the step above SET: the silhouette's solid interior
        # (alpha ≥ 240), the feathered rim excluded. It is checked in the FILE that was written
        # against the source — not in the array the file was made from.
        core_np = solid
        if core_np.any():
            src_px = np.asarray(img.convert("RGB"), dtype="uint8")[core_np]
            out_px = np.asarray(open_rgb(dst).convert("RGB"), dtype="uint8")[core_np]
            identical = bool(np.array_equal(src_px, out_px))
        notes.append("subject kept from the original (proven identical inside the matte core)"
                     if identical else
                     "subject differs from the original even without --match-light — check the output")
    res = BgResult(str(source), str(dst), how, matte, identical, shifted)
    res.notes = notes
    # Provenance names what actually made the new pixels: the background's provider when one
    # generated it, else the matte's.
    made_by = back_provider or ("local" if matte.startswith("solid") else matte)
    res.ingested = bool(ingest and ingest_output(dst, provider=made_by, prompt=how))
    return res
