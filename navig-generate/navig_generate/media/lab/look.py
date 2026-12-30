"""Brand/look check: how far an image sits from a wanted palette, and how to move it there.

One score per image (mean nearest-colour ΔE76 in CIE Lab — 0 means every pixel already
lives on the palette) and, with ``apply``, a bounded colour transfer: the image's chroma
mean is pulled toward the palette's centre while its lightness is left mostly alone, so
the look lands without flattening shading. Caps are ±18 a*/b* — beyond that the picture
stops being itself, and the report says what was moved.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from .common import LabError, delta_e, load, mean_de, out_name, rgb_to_lab, save

TOLERANCE_DE = 12.0
MAX_CHROMA_MOVE = 18.0
L_STRENGTH = 0.35


@dataclass
class LookEntry:
    path: str
    de: float
    passed: bool
    nearest: list[str] = field(default_factory=list)
    output: str | None = None
    de_after: float | None = None  # the applied file's own score: did the move help, and how much

    def to_dict(self) -> dict[str, Any]:
        return asdict_safe(self)


@dataclass
class LookResult:
    palette: list[str]
    tolerance: float
    entries: list[LookEntry]

    @property
    def ok(self) -> bool:
        return all(e.passed for e in self.entries)

    def to_dict(self) -> dict[str, Any]:
        return {"palette": self.palette, "tolerance": self.tolerance, "ok": self.ok,
                "entries": [asdict_safe(e) for e in self.entries]}


def asdict_safe(obj: Any) -> dict[str, Any]:
    from dataclasses import asdict  # noqa: PLC0415

    return asdict(obj)


def palette_from_preset(preset_id: str) -> list[str]:
    """The ``palette`` a preset declares; a preset without one is an error, not an empty list."""
    from navig.presets import catalog  # noqa: PLC0415 - core is optional in standalone use

    preset = catalog.get_preset(preset_id)
    if preset is None:
        known = [p.id for p in catalog.list_presets(tool="image")][:12]
        raise LabError(f"no such preset: {preset_id} (image presets: {', '.join(known) or 'none'})")
    palette = (preset.params or {}).get("palette") or []
    if not palette:
        raise LabError(f"{preset_id} declares no palette — give colours with --palette")
    return [str(c) for c in palette]


def _hex_to_lab(hexes: list[str]) -> "np.ndarray":
    from .. import processing  # noqa: PLC0415

    rgb = []
    for h in hexes:
        try:
            rgb.append(processing._hex_to_rgb(h))
        except (ValueError, TypeError, IndexError) as exc:
            raise LabError(f"not a colour: {h!r} — write it as #RRGGBB, e.g. #E23D28") from exc
    return rgb_to_lab(np.array(rgb, dtype="uint8"))


def _visible_lab(img: Image.Image) -> "np.ndarray":
    """Lab of the pixels a viewer sees, as ``(N, 3)``.

    A cut-out is mostly transparent, and what sits under alpha 0 is arbitrary (often black):
    measured over every pixel, a red product on a clear background scored as "dark" and the
    transfer pulled it by colours nobody can see.
    """
    lab = rgb_to_lab(np.asarray(img.convert("RGB"), dtype="uint8")).reshape(-1, 3)
    if img.mode in ("RGBA", "LA"):
        seen = np.asarray(img.getchannel("A"), dtype="uint8").reshape(-1) >= 128
        if not seen.any():
            raise LabError("the image is fully transparent — no colours to compare")
        lab = lab[seen]
    return lab


def _entry(img: Image.Image, lab_palette: "np.ndarray", tolerance: float,
           palette_hex: list[str]) -> tuple[float, bool, list[str]]:
    sample = _visible_lab(img)
    de = round(mean_de(sample, lab_palette), 1)
    if sample.shape[0] > 12000:
        sample = sample[np.linspace(0, sample.shape[0] - 1, 12000).astype(int)]
    # Which palette colour the image's own mean sits closest to = what a transfer would pull toward.
    dists = [delta_e(sample.mean(axis=0), p) for p in lab_palette]
    return de, de <= tolerance, [palette_hex[int(np.argmin(dists))]]


def transfer(img: Image.Image, lab_palette: "np.ndarray", strength: float = 1.0) -> Image.Image:
    """Pull the image's chroma toward the palette centre, gently toward its lightness."""
    rgb = np.asarray(img.convert("RGB"), dtype="uint8")
    lab = rgb_to_lab(rgb)
    mean = _visible_lab(img).mean(axis=0)  # the move is set by what is seen, applied everywhere
    centre = lab_palette.mean(axis=0)
    move_a = float(np.clip((centre[1] - mean[1]) * strength, -MAX_CHROMA_MOVE, MAX_CHROMA_MOVE))
    move_b = float(np.clip((centre[2] - mean[2]) * strength, -MAX_CHROMA_MOVE, MAX_CHROMA_MOVE))
    move_l = (centre[0] - mean[0]) * strength * L_STRENGTH
    lab = lab + np.array([move_l, move_a, move_b])
    return _lab_to_rgb(lab)


def _lab_to_rgb(lab: "np.ndarray") -> Image.Image:
    L, a, b = lab[..., 0], lab[..., 1], lab[..., 2]
    fy = (L + 16) / 116
    fx = fy + a / 500
    fz = fy - b / 200
    delta = 6.0 / 29.0
    t = np.where(fy > delta, fy ** 3, 3 * delta ** 2 * (fy - 4.0 / 29.0))
    t2 = np.where(fx > delta, fx ** 3, 3 * delta ** 2 * (fx - 4.0 / 29.0))
    t3 = np.where(fz > delta, fz ** 3, 3 * delta ** 2 * (fz - 4.0 / 29.0))
    wp = np.array([0.95047, 1.0, 1.08883])
    xyz = np.stack([t2, t, t3], axis=-1) * wp
    m = np.array([[3.2404542, -1.5371385, -0.4985314],
                  [-0.9692660, 1.8760108, 0.0415560],
                  [0.0556434, -0.2040259, 1.0572252]])
    lin = xyz @ m.T
    x = np.where(lin <= 0.0031308, lin * 12.92, 1.055 * np.power(np.clip(lin, 0, None), 1 / 2.4) - 0.055)
    return Image.fromarray(np.clip(x * 255.0, 0, 255).astype("uint8"), "RGB")


def look_check(paths: list[Path | str], *, palette: list[str] | None = None, preset: str | None = None,
               tolerance: float = TOLERANCE_DE, apply: bool = False, out_dir: Path | str | None = None,
               strength: float = 1.0) -> LookResult:
    if not paths:
        raise LabError("give at least one image (a file, or a folder's files on the command line)")
    if preset:
        palette = palette_from_preset(preset)
    if not palette:
        raise LabError("give the wanted colours: --palette '#111111,#E23D28' or --preset <image-preset>")
    if not 0.1 <= strength <= 2.0:
        raise LabError("strength is between 0.1 and 2.0")
    lab_palette = _hex_to_lab(palette)
    entries: list[LookEntry] = []
    for p in paths:
        img = load(p)[0]
        de, passed, nearest = _entry(img, lab_palette, tolerance, palette)
        entry = LookEntry(str(p), de, passed, nearest)
        if apply:
            moved = transfer(img, lab_palette, strength=strength)
            moved = moved.resize(img.size) if moved.size != img.size else moved
            if img.mode == "RGBA":  # a colour move must not throw away the transparency
                moved = moved.convert("RGBA")
                moved.putalpha(img.getchannel("A"))
            entry.output = save(moved, out_name(p, out_dir, "look"))
            entry.de_after = round(mean_de(_visible_lab(moved), lab_palette), 1)
        entries.append(entry)
    return LookResult(palette, tolerance, entries)
