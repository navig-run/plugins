"""Convert and shrink images, assemble PDFs and read text from pictures.

Every operation writes a new file: the source is only read, an existing file is never
overwritten, and camera metadata (capture date, GPS, colour profile) is kept unless the
caller asks to strip it.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from navig_explore.imaging import register_heif

SOURCE_EXT = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".heic", ".heif"})
_FORMATS = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP", "tif": "TIFF", "tiff": "TIFF", "bmp": "BMP"}
_KEEPS_EXIF = frozenset({"JPEG", "PNG", "WEBP", "TIFF"})


class ImageOpError(RuntimeError):
    """A request that cannot be carried out (unknown format, missing tool or package)."""


def natural_key(path: Path) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", path.name)]


def sources(target: Path, suffixes: frozenset[str] = SOURCE_EXT) -> list[Path]:
    """One file, or the matching files directly inside a folder, in natural order."""
    if target.is_file():
        return [target]
    return sorted((p for p in target.iterdir() if p.is_file() and p.suffix.lower() in suffixes), key=natural_key)


def free_name(path: Path) -> Path:
    candidate, n = path, 2
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}-{n}{path.suffix}")
        n += 1
    return candidate


def parse_resize(spec: str) -> tuple[int, int] | float:
    """``1600x1200`` (fit inside) or ``50%``."""
    match = re.fullmatch(r"(\d+)x(\d+)", spec.lower())
    if match and int(match[1]) and int(match[2]):
        return int(match[1]), int(match[2])
    match = re.fullmatch(r"(\d+(?:\.\d+)?)%", spec)
    if match and float(match[1]) > 0:
        return float(match[1]) / 100
    raise ImageOpError(f"--resize wants WIDTHxHEIGHT or a percentage, not {spec!r}")


def convert(source: Path, out_dir: Path, *, to: str, resize: str | None = None, quality: int = 90,
            strip: bool = False) -> dict:
    """Write *source* as *to* into *out_dir*. Returns ``{source, output, notes}``."""
    from PIL import Image, ImageOps  # noqa: PLC0415

    fmt = _FORMATS.get(to.lower().lstrip("."))
    if fmt is None:
        raise ImageOpError(f"unknown format {to!r} (one of {', '.join(sorted(_FORMATS))})")
    size = parse_resize(resize) if resize else None
    register_heif()
    notes: list[str] = []
    with Image.open(source) as opened:
        if getattr(opened, "n_frames", 1) > 1:
            notes.append("animated or multi-page: only the first frame is written")
        image = opened
        exif, icc = opened.info.get("exif") or opened.getexif().tobytes(), opened.info.get("icc_profile")
        if strip:
            image = ImageOps.exif_transpose(opened)  # without the tag the pixels must be upright
            exif = b""
        if isinstance(size, tuple):
            image = image.copy()
            image.thumbnail(size, Image.Resampling.LANCZOS)
        elif size:
            image = image.resize((max(1, round(image.width * size)), max(1, round(image.height * size))),
                                 Image.Resampling.LANCZOS)
        if fmt == "JPEG" and image.mode not in ("RGB", "L", "CMYK"):
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
            notes.append("transparency flattened on white")
        options: dict = {}
        if fmt in ("JPEG", "WEBP"):
            options["quality"] = quality
        if icc:
            options["icc_profile"] = icc
        if exif and fmt in _KEEPS_EXIF:
            options["exif"] = exif
        elif exif and not strip:
            notes.append(f"{fmt} cannot hold the metadata")
        out_dir.mkdir(parents=True, exist_ok=True)
        ext = "jpg" if fmt == "JPEG" else to.lower().lstrip(".")
        target = free_name(out_dir / f"{source.stem}.{ext}")
        try:
            image.save(target, fmt, **options)
        except Exception:
            target.unlink(missing_ok=True)  # our own half-written output
            raise
    shutil.copystat(source, target)
    return {"source": str(source), "output": str(target), "notes": notes}


def optimize(source: Path, out_dir: Path) -> dict:
    """Losslessly smaller copy of a JPEG or PNG; nothing is written when it would not shrink."""
    from PIL import Image, ImageChops  # noqa: PLC0415

    result = {"source": str(source), "output": "", "before": source.stat().st_size, "after": 0, "skipped": ""}
    suffix = source.suffix.lower()
    if suffix not in (".jpg", ".jpeg", ".png"):
        return {**result, "skipped": "only JPEG and PNG can be shrunk without loss"}
    jpegtran = shutil.which("jpegtran")
    if suffix != ".png" and not jpegtran:
        return {**result, "skipped": "jpegtran not on PATH (a lossless JPEG rewrite needs it)"}
    out_dir.mkdir(parents=True, exist_ok=True)
    target = free_name(out_dir / source.name)
    try:
        if suffix == ".png":
            with Image.open(source) as image:
                if getattr(image, "n_frames", 1) > 1:
                    return {**result, "skipped": "animated PNG"}
                extra = {k: image.info[k] for k in ("exif", "icc_profile", "dpi", "transparency") if k in image.info}
                text = getattr(image, "text", None)
                if text:
                    from PIL.PngImagePlugin import PngInfo  # noqa: PLC0415

                    info = PngInfo()
                    for key, value in text.items():
                        info.add_itxt(key, value)
                    extra["pnginfo"] = info
                image.save(target, "PNG", optimize=True, **extra)
                with Image.open(target) as written:
                    if written.mode != image.mode or ImageChops.difference(
                            written.convert("RGBA"), image.convert("RGBA")).getbbox(alpha_only=False):
                        return {**result, "skipped": "rewrite would change pixels"}
        else:
            done = subprocess.run([jpegtran, "-optimize", "-copy", "all", "-outfile", str(target), str(source)],
                                  capture_output=True, encoding="utf-8", errors="replace", timeout=300, check=False)
            if done.returncode != 0:
                return {**result, "skipped": f"jpegtran failed: {done.stderr.strip()[:150]}"}
        after = target.stat().st_size
        if after >= result["before"]:
            return {**result, "skipped": "already as small as it gets"}
        shutil.copystat(source, target)
        result.update(output=str(target), after=after)
        target = None  # keep it
        return result
    finally:
        if target is not None:
            target.unlink(missing_ok=True)


def ocr(source: Path, *, lang: str = "eng", timeout: int = 300) -> str:
    """Text in one image, read by the local Tesseract."""
    tesseract = shutil.which("tesseract")
    if not tesseract:
        raise ImageOpError("tesseract not on PATH (winget install UB-Mannheim.TesseractOCR)")
    done = subprocess.run([tesseract, str(source), "stdout", "-l", lang], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, check=False)
    if done.returncode != 0:
        raise ImageOpError(done.stderr.strip()[:200] or f"tesseract exit {done.returncode}")
    return done.stdout.strip()


def _pypdf():
    try:
        import pypdf  # noqa: PLC0415
    except ImportError as exc:
        raise ImageOpError("PDF work needs pypdf: pip install pypdf") from exc
    return pypdf


def pdf_merge(inputs: list[Path], output: Path) -> int:
    """Join PDFs into *output* (which must not exist). Returns the page count."""
    pypdf = _pypdf()
    writer = pypdf.PdfWriter()
    for path in inputs:
        writer.append(str(path))
    with output.open("xb") as fh:
        writer.write(fh)
    return len(writer.pages)


def pdf_split(source: Path, out_dir: Path) -> list[Path]:
    pypdf = _pypdf()
    reader = pypdf.PdfReader(str(source))
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for number, page in enumerate(reader.pages, 1):
        writer = pypdf.PdfWriter()
        writer.add_page(page)
        target = free_name(out_dir / f"{source.stem}-p{number:03d}.pdf")
        with target.open("xb") as fh:
            writer.write(fh)
        written.append(target)
    return written


def pdf_compress(source: Path, output: Path) -> tuple[int, int]:
    """Lossless stream compression. Writes *output* only when it is smaller; returns (before, after)."""
    pypdf = _pypdf()
    writer = pypdf.PdfWriter(clone_from=str(source))
    for page in writer.pages:
        page.compress_content_streams()
    writer.compress_identical_objects()
    before = source.stat().st_size
    with output.open("xb") as fh:
        writer.write(fh)
    after = output.stat().st_size
    if after >= before:
        output.unlink()
    return before, after


def images_to_pdf(inputs: list[Path], output: Path) -> int:
    """One page per image, in the given order."""
    from PIL import Image, ImageOps  # noqa: PLC0415

    if not inputs:
        raise ImageOpError("no images to put in the PDF")
    if output.exists():
        raise ImageOpError(f"already exists: {output}")
    register_heif()
    pages = []
    for path in inputs:
        with Image.open(path) as image:
            pages.append(ImageOps.exif_transpose(image).convert("RGB"))
    pages[0].save(output, "PDF", save_all=True, append_images=pages[1:])
    return len(pages)
