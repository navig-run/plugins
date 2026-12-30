"""Colour match between shots: give clip B the colour of clip (or picture) A.

Twelve frames of each are measured in CIE Lab; B is moved toward A's per-channel mean and
spread (Reinhard transfer, ``strength`` 0–1). The move is baked into a 33-point 3D LUT
(``.cube``, usable in any editor too) and applied with ffmpeg's ``lut3d``, so the grade is
smooth and identical on every frame. The report gives the colour distance (ΔE, mean Lab
difference) before and after.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from navig_video.lab.common import VideoLabError, ffmpeg, frames, out_name, probe

LUT_N = 33
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}


@dataclass
class MatchResult:
    source: str
    reference: str
    output: str | None
    lut: str
    delta_e_before: float
    delta_e_after: float
    strength: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _samples(path: Path, n: int = 12) -> np.ndarray:
    import cv2

    if path.suffix.lower() in IMAGE_EXTS:
        img = cv2.cvtColor(cv2.imread(str(path)), cv2.COLOR_BGR2RGB)
        return cv2.resize(img, (256, int(256 * img.shape[0] / img.shape[1])))[None]
    info = probe(path)
    fps = max(0.2, n / max(info.duration, 1e-3))
    out = list(frames(path, width=256, height=int(round(256 * info.height / info.width / 2) * 2), fps=fps))[:n]
    if not out:
        raise VideoLabError(f"no frames could be read from {path.name}")
    return np.stack(out)


def _lab(rgb_u8: np.ndarray) -> np.ndarray:
    import cv2

    flat = rgb_u8.reshape(-1, 1, 3).astype(np.float32) / 255.0
    return cv2.cvtColor(flat, cv2.COLOR_RGB2LAB).reshape(-1, 3)


def _stats(lab: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    return lab.mean(0), lab.std(0) + 1e-6


def transfer(rgb01: np.ndarray, src_stats, ref_stats, strength: float) -> np.ndarray:
    import cv2

    ms, ss = src_stats
    mr, sr = ref_stats
    lab = cv2.cvtColor(rgb01.reshape(-1, 1, 3).astype(np.float32), cv2.COLOR_RGB2LAB).reshape(-1, 3)
    moved = (lab - ms) / ss * sr + mr
    lab = lab + strength * (moved - lab)
    lab[:, 0] = np.clip(lab[:, 0], 0, 100)
    out = cv2.cvtColor(lab.reshape(-1, 1, 3).astype(np.float32), cv2.COLOR_LAB2RGB).reshape(rgb01.shape)
    return np.clip(out, 0, 1)


def write_cube(path: Path, src_stats, ref_stats, strength: float) -> Path:
    g = np.linspace(0, 1, LUT_N, dtype=np.float32)
    b, gg, r = np.meshgrid(g, g, g, indexing="ij")  # .cube order: red changes fastest
    rgb = np.stack([r, gg, b], axis=-1).reshape(-1, 3)
    out = transfer(rgb, src_stats, ref_stats, strength)
    lines = ["TITLE \"navig color match\"", f"LUT_3D_SIZE {LUT_N}", "DOMAIN_MIN 0 0 0", "DOMAIN_MAX 1 1 1"]
    lines += [f"{v[0]:.6f} {v[1]:.6f} {v[2]:.6f}" for v in out]
    path.write_text("\n".join(lines) + "\n", encoding="ascii")
    return path


def delta_e(a_lab: np.ndarray, b_lab: np.ndarray) -> float:
    return float(np.linalg.norm(a_lab.mean(0) - b_lab.mean(0)))


def color_match(src: Path | str, reference: Path | str, *, strength: float = 0.8, out_dir: Path | str | None = None) -> MatchResult:
    from navig_media_core.media.video_edit import escape_filter_path

    if not 0.0 < strength <= 1.0:
        raise VideoLabError("strength is between 0 and 1")
    s_path, r_path = Path(src), Path(reference)
    s_lab, r_lab = _lab(_samples(s_path)), _lab(_samples(r_path))
    s_st, r_st = _stats(s_lab), _stats(r_lab)
    lut = out_name(s_path, out_dir, "match", ".cube")
    write_cube(lut, s_st, r_st, strength)
    after = _lab((transfer(_samples(s_path).astype(np.float32) / 255.0, s_st, r_st, strength) * 255).astype(np.uint8))
    res = MatchResult(str(s_path), str(r_path), None, str(lut), round(delta_e(s_lab, r_lab), 2), round(delta_e(after, r_lab), 2),
                      strength)
    dst = out_name(s_path, out_dir, "matched", ".mp4" if s_path.suffix.lower() not in IMAGE_EXTS else s_path.suffix)
    if s_path.suffix.lower() in IMAGE_EXTS:
        ffmpeg("-i", str(s_path), "-vf", f"lut3d='{escape_filter_path(lut)}'", str(dst), what="grading the picture")
    else:
        ffmpeg("-i", str(s_path), "-vf", f"lut3d='{escape_filter_path(lut)}'", "-c:v", "libx264", "-preset", "medium",
               "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "copy", str(dst), what="grading the clip")
    res.output = str(dst)
    (dst.parent / (dst.name + ".json")).write_text(json.dumps(res.to_dict(), indent=2), encoding="utf-8")
    return res
