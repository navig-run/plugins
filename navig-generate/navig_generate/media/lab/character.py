"""Character consistency: the same character in new scenes, measured against its sheet.

Reference images go to the Gemini image models as inline data (they are what "keep the
character" means to the model), and every result is **scored** against them with the
open_clip embeddings navig already uses for image search — cosine over unit vectors.

Without ``--min-similarity`` the score is reported and the first result is kept (nothing is
wasted); with it, results below the threshold are re-rolled up to ``--tries``, and if the
bar is never met the best attempt is still returned with that stated plainly — a
consistency number is a measurement, not a pass/fail claim.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from .common import (LabError, ingest_output, open_bytes, open_rgb, out_name, save, upload_copy)


@dataclass
class Attempt:
    index: int
    similarity: float
    output: str | None   # None once a rejected attempt's file was removed (it is not kept)
    accepted: bool
    candidates: int = 1  # images generated in this attempt; the best-scoring one is reported


@dataclass
class CharacterResult:
    prompt: str
    references: list[str]
    output: str | None
    best_similarity: float
    threshold: float | None
    attempts: list[Attempt] = field(default_factory=list)
    ingested: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def met_threshold(self) -> bool | None:
        """``None`` with no bar set; else whether any kept attempt reached it."""
        if self.threshold is None:
            return None
        return any(a.accepted for a in self.attempts)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "met_threshold": self.met_threshold}


from dataclasses import asdict  # noqa: E402 - serialises the dataclass above


def _rotated(path: Path) -> bool:
    """True when the file's pixels are not upright (an EXIF orientation other than 1)."""
    try:
        with Image.open(path) as im:
            return im.getexif().get(0x0112, 1) not in (0, 1)
    except (OSError, ValueError):
        return False


def _embed(pil_images: list[Image.Image]) -> "np.ndarray":
    try:
        from navig_explore.vision.embed import embed_images  # noqa: PLC0415
    except ImportError as exc:
        raise LabError("scoring needs the navig-explore plugin (image embeddings): "
                       "pip install navig-explore") from exc
    try:
        vecs = embed_images(pil_images)
    except Exception as exc:  # noqa: BLE001 - torch/model problems carry their own long message
        raise LabError(f"could not embed images for scoring: {exc}") from exc
    if vecs is None or len(vecs) != len(pil_images):
        raise LabError("the embedding model returned nothing usable")
    return np.asarray(vecs, dtype="float32")


def _cos(a: "np.ndarray", b: "np.ndarray") -> float:
    return float(np.dot(a, b))


def character(scene: str, references: list[Path | str], *, n: int = 1, tries: int = 3,
              min_similarity: float | None = None, out_dir: Path | str | None = None,
              allow_cloud: bool = False, ingest: bool = True, provider: str | None = None) -> CharacterResult:
    if not allow_cloud:
        raise LabError("generating images uses a cloud provider (billed) — allow cloud processing")
    if not references:
        raise LabError("give at least one reference picture: --ref sheet.png")
    if not scene.strip():
        raise LabError("give the scene to draw: \"the character reading on a night train\"")
    if min_similarity is not None and not (-1.0 <= min_similarity <= 1.0):
        raise LabError("--min-similarity is a cosine: -1..1 (same character ≈ 0.5–0.85)")
    if not 1 <= n <= 4:
        raise LabError("--count must be 1–4 images per attempt")
    refs = [Path(r) for r in references]
    # Kontext edits from one picture; several references need Gemini, which blends them.
    provider = provider or ("kontext" if len(refs) == 1 else "gemini_flash")
    if provider == "kontext" and len(refs) > 1:
        raise LabError("kontext takes one reference picture — pass a single --ref, or --provider gemini_flash")
    missing = [str(r) for r in refs if not r.is_file()]
    if missing:
        raise LabError(f"reference image not found: {', '.join(missing)}")
    ref_imgs = [open_rgb(r) for r in refs]
    # The provider reads the FILE: a phone photo whose rotation is only an EXIF tag would be
    # sent sideways while it is scored upright. Those (only those) go as upright copies.
    import tempfile  # noqa: PLC0415

    upright_dir = tempfile.TemporaryDirectory(prefix="navig-char-")
    send = [upload_copy(im, upright_dir.name, f"ref{i}.png") if _rotated(r) else r
            for i, (r, im) in enumerate(zip(refs, ref_imgs))]
    ref_vecs = _embed(ref_imgs)
    target = ref_vecs.mean(axis=0)
    target /= np.linalg.norm(target) + 1e-9

    from .common import generate_image  # noqa: PLC0415

    result = CharacterResult(scene.strip(), [str(r) for r in refs], None, float("-inf"), min_similarity)
    last = max(1, tries)
    for attempt in range(1, last + 1):
        try:
            made = generate_image(prompt=scene.strip(), provider=provider, n=n, allow_cloud=allow_cloud,
                                  reference_images=send)
            if not made:
                raise LabError("the provider returned no image")
            # n candidates per attempt: all are scored in one embedding batch, the closest is kept.
            candidates = [open_bytes(m) for m in made]  # scoring is size-independent
            scores = [_cos(v, target) for v in _embed(candidates)]
        except Exception as exc:  # noqa: BLE001 - provider, download or decode: re-raised when nothing is kept yet
            if result.output is None:
                if isinstance(exc, LabError):
                    raise
                raise LabError(f"image generation failed: {exc}") from exc
            # An earlier attempt is already paid for and on disk: a failed re-roll must not
            # throw it away with a traceback — stop and return the best one, saying why.
            result.notes.append(f"attempt {attempt} failed ({exc}) — stopped re-rolling")
            break
        best =int(np.argmax(scores))
        score = scores[best]
        dst = out_name(Path(refs[0]), out_dir, "character" if attempt == 1 else f"character-{attempt}", ".png")
        save(candidates[best].convert("RGB"), dst)
        accepted = True
        if min_similarity is not None:
            accepted = score >= min_similarity
        result.attempts.append(Attempt(attempt, round(score, 3), str(dst), accepted, len(candidates)))
        if result.output is None or score > result.best_similarity:
            result.output, result.best_similarity = str(dst), round(score, 3)
        if accepted:
            break
        if attempt < last:
            result.notes.append(f"attempt {attempt}: similarity {score:.3f} below "
                                f"{min_similarity:.3f} — re-rolling")
    if result.output and result.threshold is not None and result.best_similarity < result.threshold:
        result.notes.append(f"best attempt {result.best_similarity:.3f} never reached "
                            f"{result.threshold:.3f} after {len(result.attempts)} — "
                            "returned as the closest, not as a pass")
    # Rejected attempts are never left lying next to the result that was kept — and the
    # report must not point at the files it just removed.
    for attempt in result.attempts:
        if attempt.output and attempt.output != result.output:
            Path(attempt.output).unlink(missing_ok=True)
            attempt.output = None
    if ingest and result.output:
        result.ingested = ingest_output(Path(result.output), provider=provider, prompt=scene.strip())
    upright_dir.cleanup()
    return result
