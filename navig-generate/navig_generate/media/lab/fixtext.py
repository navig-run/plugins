"""Fix garbled text in an image: read what is there, replace it, read it back.

Three steps, each verifiable:

1. **Read** — Tesseract (via the same install ``navig.core.ocr`` already checks) groups the
   detected words into lines with boxes and confidence. The line with the largest box is
   the one being fixed; ``--line`` picks another when several carry text.
2. **Replace** — the line's box is dilated, its interior rebuilt from a heavy blur of the
   whole image (text sits on backgrounds, so the surrounding is the honest estimate) and the
   intended string is drawn to fit the box, in whichever of black/white reads better there.
3. **Read again** — the result is OCR'd a second time and reported: what it said before,
   what it says now, and whether the intended text is now legible. The command does not
   claim success from having drawn something.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .common import LabError, load, out_name, save

MIN_CONFIDENCE = 50
DILATE = 0.18  # box growth, per side, as a fraction of the line height
FEATHER = 0.12


@dataclass
class TextLine:
    text: str
    box: tuple[int, int, int, int]  # left, top, right, bottom
    confidence: float
    index: int

    @property
    def area(self) -> int:
        x0, t, r, b = self.box
        return max(0, r - x0) * max(0, b - t)


@dataclass
class FixResult:
    source: str
    output: str
    line_index: int
    wanted: str
    before: str
    after: str
    expected_seen: bool
    box: tuple[int, int, int, int]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _tess():
    """(pytesseract, lang) — or LabError naming why OCR cannot run here."""
    from navig.core import ocr as core_ocr  # noqa: PLC0415 - the installed-OCR gate

    reason = core_ocr.ocr_unavailable_reason()
    if reason:
        raise LabError(f"text detection needs OCR: {reason}")
    try:
        import pytesseract  # noqa: PLC0415 - core.ocr already proved this importable
    except ImportError as exc:  # pragma: no cover - core checks the same package
        raise LabError(f"pytesseract is not installed: {exc}") from exc
    return pytesseract, core_ocr.ocr_language()


def _ocr(img: Image.Image) -> list[TextLine]:
    pytesseract, lang = _tess()
    data = pytesseract.image_to_data(img, lang=lang or None, output_type=pytesseract.Output.DICT)
    lines: dict[tuple[int, int], list[int]] = {}
    for i, word in enumerate(data["text"]):
        if not str(word).strip():
            continue
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            continue
        if conf < MIN_CONFIDENCE:
            continue
        key = (int(data["block_num"][i]), int(data["par_num"][i]))
        lines.setdefault(key, []).append(i)
    out: list[TextLine] = []
    for order, key in enumerate(sorted(lines)):
        idxs = lines[key]
        left = min(int(data["left"][i]) for i in idxs)
        top = min(int(data["top"][i]) for i in idxs)
        right = max(int(data["left"][i]) + int(data["width"][i]) for i in idxs)
        bottom = max(int(data["top"][i]) + int(data["height"][i]) for i in idxs)
        text = " ".join(str(data["text"][i]).strip() for i in idxs if str(data["text"][i]).strip())
        conf = float(np.mean([float(data["conf"][i]) for i in idxs]))
        out.append(TextLine(text, (left, top, right, bottom), round(conf), order))
    out.sort(key=lambda ln: -ln.area)  # biggest text first: that is usually the one that is wrong
    for i, ln in enumerate(out):
        ln.index = i
    return out


def _read(img: Image.Image, box: tuple[int, int, int, int] | None = None) -> str:
    """Everything OCR can make of an image (or of one padded region) — the before/after proof.

    A tight crop of big glyphs reads as nothing: they touch the edge, and Tesseract gives
    up rather than guesses. The region is padded by a third of its own height before reading.
    """
    pytesseract, lang = _tess()
    if box is not None:
        x0, y0, x1, y1 = box
        pad = max(4, (y1 - y0) // 3)
        box = (max(0, x0 - pad), max(0, y0 - pad), min(img.width, x1 + pad), min(img.height, y1 + pad))
        img = img.crop(box)
    return " ".join(pytesseract.image_to_string(img, lang=lang or None).split())


def _read_for(img: Image.Image, wanted: str, box: tuple[int, int, int, int] | None = None) -> tuple[str, str | None]:
    """(read-back text, the language it matched in) — trying every installed OCR language.

    A ``rus+eng`` model reads ambiguous uppercase the other way (OPEN → ОРЕМ), so one
    language's confusion must not decide whether the fix worked. ``None`` = no installed
    language could read it.
    """
    from navig.core import ocr as core_ocr  # noqa: PLC0415

    seen = _normalise(wanted)
    tried: list[str] = []
    for lang in [core_ocr.ocr_language(), *sorted(core_ocr.installed_ocr_languages())]:
        if not lang or lang in tried:
            continue
        tried.append(lang)
        pytesseract, _ = _tess()
        try:
            text = " ".join(pytesseract.image_to_string(
                img if box is None else img.crop(_padded(img, box)), lang=lang).split())
        except Exception:  # noqa: BLE001 - a language pack that fails just did not match
            continue
        if seen and seen in _normalise(text):
            return text, lang
    return "", None


def _padded(img: Image.Image, box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = box
    pad = max(4, (y1 - y0) // 3)
    return (max(0, x0 - pad), max(0, y0 - pad), min(img.width, x1 + pad), min(img.height, y1 + pad))


def _rebuild_background(img: Image.Image, box: tuple[int, int, int, int]) -> Image.Image:
    """The line's interior, rebuilt from a heavy blur of the picture itself."""
    x0, t, r, b = box
    radius = max(6, int((b - t) * 1.2))
    blurred = img.filter(ImageFilter.GaussianBlur(radius))
    region = blurred.crop(box)
    # keep the region's own brightness so it does not flatten against the neighbours
    inner = np.asarray(img.crop(box).convert("RGB"), dtype="float64")
    outer = np.asarray(region.convert("RGB"), dtype="float64")
    shift = (inner.reshape(-1, 3).mean(0) - outer.reshape(-1, 3).mean(0)).clip(-40, 40)
    fixed = np.clip(outer + shift, 0, 255).astype("uint8")
    out = img.copy()
    out.paste(Image.fromarray(fixed, "RGB"), (x0, t))
    return out


#: Bold sans faces tried in order; the first that has a real glyph for every character wins.
#: Pillow's bundled face is Latin-only, so Cyrillic/Greek/accented text needs a system face.
FONT_CANDIDATES = (
    "C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/Library/Fonts/Arial Unicode.ttf",
)


def pick_font(text: str) -> str | None:
    """Path of a face that covers every character of ``text``; ``None`` = Pillow's default."""
    from ...statement import covers  # noqa: PLC0415 - the glyph-coverage test the statements use

    for path in FONT_CANDIDATES:
        if Path(path).is_file() and covers(path, text):
            return path
    return None


def _face(path: str | None, size: int):
    return ImageFont.truetype(path, size) if path else ImageFont.load_default(size=size)


def _draw_fitted(img: Image.Image, box: tuple[int, int, int, int], text: str,
                 font_path: str | None = None, notes: list[str] | None = None) -> Image.Image:
    x0, t, r, b = box
    w, h = max(4, r - x0), max(6, b - t)
    # ``img`` already carries the rebuilt background inside the box: its mean IS the tone the
    # text sits on (sampling a strip above/below fell back to ONE corner pixel at the frame edge).
    bg = np.asarray(img.convert("RGB").crop(box), dtype="float64").reshape(-1, 3).mean(0)
    fg = np.array([20, 20, 20]) if bg.mean() > 140 else np.array([245, 245, 245])
    size = max(8, int(h * 0.78))
    draw = ImageDraw.Draw(img)
    # binary search the largest size that fits the width (a 1 px step loop re-opened the face
    # hundreds of times on a big sign)
    lo, hi = 8, size
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text, font=_face(font_path, mid)) <= w * 1.02:
            lo = mid
        else:
            hi = mid - 1
    size = lo
    font = _face(font_path, size)
    lines = [text]
    if draw.textlength(text, font=font) > w * 1.02:  # still too wide: wrap on words
        words, lines, cur = text.split(), [], ""
        for word in words:
            trial = f"{cur} {word}".strip()
            if draw.textlength(trial, font=font) <= w or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
    step = int(size * 1.15)
    y = t + max(0, (h - step * len(lines)) // 2)
    room = max(1, h // max(step - 2, 1))
    if len(lines) > room and notes is not None:
        notes.append(f"the text needs {len(lines)} lines but the box holds {room} — "
                     f"only {' / '.join(lines[:room])!r} was drawn; give shorter text or fix a larger line")
    for ln in lines[:room]:
        tw = draw.textlength(ln, font=font)
        draw.text((x0 + max(0, (w - tw) // 2), y), ln, font=font, fill=tuple(int(v) for v in fg))
        y += step
    return img


def fix_text(src: Path | str, wanted: str, *, line: int = 0, out_dir: Path | str | None = None) -> FixResult:
    if not wanted.strip():
        raise LabError("give the text that should be there: --text 'OPEN 24H'")
    path = Path(src)
    img = load(path)[0]
    lines = _ocr(img)
    if not lines:
        raise LabError("no readable text found in this image — nothing to fix")
    if line < 0 or line >= len(lines):
        raise LabError(f"--line must be 0–{len(lines) - 1} (found {len(lines)} text block(s))")
    target = lines[line]
    x0, t, r, b = target.box
    grow = int((b - t) * DILATE)
    box = (max(0, x0 - grow), max(0, t - grow),
           min(img.width, r + grow), min(img.height, b + grow))
    before = _read(img, target.box)
    notes: list[str] = []
    font_path = pick_font(wanted.strip())
    if font_path is None and not wanted.strip().isascii():
        notes.append("no installed font covers every character of the text — some may draw as boxes")
    rebuilt = _rebuild_background(img, box)
    drawn = _draw_fitted(rebuilt, box, wanted.strip(), font_path, notes)
    # feather: soften the replaced strip's edges back into the untouched picture
    mask = Image.new("L", img.size, 0)
    inner = Image.new("L", (box[2] - box[0], box[3] - box[1]), 255)
    mask.paste(inner.filter(ImageFilter.GaussianBlur(max(2, int((box[3] - box[1]) * FEATHER)))), (box[0], box[1]))
    out_img = Image.composite(drawn, img, mask)
    dst = out_name(path, out_dir, "fixed-text", ".png")
    save(out_img, dst)
    after, matched_in = _read_for(out_img, wanted, target.box)
    if not matched_in:  # nothing matched: keep the best single-language read for the report
        after = _read(out_img, target.box)
    expected = matched_in is not None
    if expected:
        notes.append(f"read back as the intended text with the {matched_in!r} OCR language")
    if not expected:
        notes.append("the intended text is not clearly readable in the result — check the file before using it")
    if len(lines) > 1:
        notes.append(f"{len(lines)} text blocks found; this fixed #{line} (the largest by default)")
    return FixResult(str(path), str(dst), line, wanted.strip(), before, after, expected, box, notes)


def _normalise(s: str) -> str:
    """Letters and digits only, case-folded — in ANY script.

    ``[^a-z0-9]`` turned Cyrillic, Greek or accented text into an empty string, and an empty
    expectation can never be "seen": every non-English fix was reported as unreadable.
    """
    return re.sub(r"[\W_]+", "", s.casefold())
