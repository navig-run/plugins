"""Metadata scan/strip engine for navig-exif.

Two back-ends, one result shape:

* **ExifTool** (preferred) — when ``exiftool`` is on PATH, ``EXIFTOOL`` points at
  the binary, or ``~/.navig/tools/exiftool`` holds one. Complete tag coverage and
  lossless stripping (``-all=``). ExifTool is Artistic/GPL: shell out, never link
  or redistribute.
* **Pure-Python fallback** — Pillow (images), pypdf (PDF), stdlib ``zipfile`` +
  ElementTree (OOXML: .docx/.xlsx/.pptx). Enough for the common share-safety
  cases without a binary; JPEG strip re-encodes, which the result notes.

Nothing here imports ``navig``; it is the same engine standalone and in the Harbor.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, Optional
from xml.etree import ElementTree as ET

IMAGE_EXTS = {".jpg", ".jpeg", ".jpe", ".tif", ".tiff", ".png", ".webp", ".heic", ".avif"}
OOXML_EXTS = {".docx", ".docm", ".xlsx", ".xlsm", ".pptx", ".pptm"}
PDF_EXTS = {".pdf"}

# OOXML metadata namespaces (the two parts that carry identity).
_CORE_NS = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
_DC_NS = "http://purl.org/dc/elements/1.1/"
_DCTERMS_NS = "http://purl.org/dc/terms/"
_APP_NS = "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"

_DOC_IDENTITY = {
    "creator", "lastmodifiedby", "author", "company", "manager", "owner",
    "copyright", "byline", "credit", "title", "subject", "description",
    "keywords", "category", "contentstatus",
}

# ExifTool reports OOXML/PDF identity under XML/XMP-dc/Doc groups; the fallback
# uses DOC/PDF. Treat all of them as the document family.
_DOC_GROUPS = ("doc", "xmp", "xml", "pdf", "iptc")


def _doc_group(group: str) -> bool:
    g = group.lower()
    return any(g == name or g.startswith(name) for name in _DOC_GROUPS)


class EngineError(RuntimeError):
    """A scan/strip operation could not complete."""


@dataclass(frozen=True)
class Finding:
    tag: str
    value: str
    risk: str  # high | medium | low
    group: str = ""

    def as_dict(self) -> dict:
        return {"tag": self.tag, "value": self.value, "risk": self.risk, "group": self.group}


@dataclass
class ScanResult:
    path: Path
    backend: str
    findings: list[Finding] = field(default_factory=list)
    note: str = ""

    @property
    def risk(self) -> str:
        order = {"high": 3, "medium": 2, "low": 1}
        return max((f.risk for f in self.findings), key=order.get, default="none")

    def as_dict(self) -> dict:
        return {
            "path": str(self.path),
            "backend": self.backend,
            "risk": self.risk,
            "findings": [f.as_dict() for f in self.findings],
            "note": self.note,
        }


@dataclass
class StripResult:
    path: Path
    out: Path
    backend: str
    removed: list[str] = field(default_factory=list)
    note: str = ""

    def as_dict(self) -> dict:
        return {
            "path": str(self.path),
            "out": str(self.out),
            "backend": self.backend,
            "removed": self.removed,
            "note": self.note,
        }


# ── back-end discovery ───────────────────────────────────────────────────────

def find_exiftool() -> Optional[str]:
    """Return the ExifTool executable path, or None for the pure-Python fallback."""
    env = os.environ.get("EXIFTOOL")
    if env and os.path.isfile(env):
        return env
    for name in ("exiftool.exe", "exiftool"):
        found = shutil.which(name)
        if found:
            return found
    for base in (Path.home() / ".navig" / "tools" / "exiftool", Path.home() / ".navig" / "tools"):
        for name in ("exiftool.exe", "exiftool"):
            candidate = base / name
            if os.path.isfile(candidate):
                return str(candidate)
    return None


def exiftool_version(exe: str) -> Optional[str]:
    try:
        proc = subprocess.run(
            [exe, "-ver"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, check=False,
        )
        return (proc.stdout or "").strip() or None
    except OSError:
        return None


# ── scanning ─────────────────────────────────────────────────────────────────

def collect_files(paths: Iterable[Path | str], recursive: bool = False) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if os.path.isdir(p):
            it = p.rglob("*") if recursive else p.glob("*")
            files.extend(sorted(f for f in it if os.path.isfile(f)))
        elif os.path.isfile(p):
            files.append(p)
        else:
            raise EngineError(f"path not found: {p}")
    return files


def scan(paths: Iterable[Path | str], recursive: bool = False) -> list[ScanResult]:
    files = collect_files(paths, recursive=recursive)
    if not files:
        return []
    exe = find_exiftool()
    if exe:
        return _scan_exiftool(exe, files)
    return [_scan_fallback(f) for f in files]


# ── classification ───────────────────────────────────────────────────────────

_GPS = re.compile(r"(?i)gps|latitude|longitude|altitude|position|geolocation")
_SERIAL = re.compile(r"(?i)serial|cameraowner|ownername|copyright|artist|byline|credit")
_DEVICE = re.compile(r"(?i)make|model|lens|firmware|software")
_TIME = re.compile(r"(?i)date|time")


def classify(group: str, tag: str) -> str:
    """Map a metadata tag to a privacy risk: high | medium | low."""
    g, t = group.lower(), tag.lower()
    if g == "gps" or _GPS.search(t):
        return "high"
    if _doc_group(g) and any(key in t for key in _DOC_IDENTITY):
        return "high"
    if g == "pdf":
        if "author" in t:
            return "high"
        if "creator" in t or "producer" in t:
            return "low"
    if _SERIAL.search(t):
        return "high"
    if _DEVICE.search(t):
        return "medium"
    if _TIME.search(t):
        return "medium"
    return "low"


def _keep(group: str, risk: str) -> bool:
    """Drop low-risk noise (orientation, resolution, ICC) but keep whole document blocks."""
    return risk in ("high", "medium") or _doc_group(group)


def _fmt(value: object) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if isinstance(value, (list, tuple)):
        value = ", ".join(_fmt(v) for v in value)
    text = " ".join(str(value).split())
    return text[:120]


def _add(findings: list[Finding], group: str, tag: str, value: object, include_all: bool = False) -> None:
    text = _fmt(value)
    if not text or text.lower() in ("none", "0"):
        return
    risk = classify(group, tag)
    if not include_all and not _keep(group, risk):
        return
    findings.append(Finding(tag=tag, value=text, risk=risk, group=group))


def _sorted(findings: list[Finding]) -> list[Finding]:
    order = {"high": 0, "medium": 1, "low": 2}
    return sorted(findings, key=lambda f: (order[f.risk], f.group, f.tag))


# ── ExifTool back-end ────────────────────────────────────────────────────────

_SKIP_GROUPS = {"system", "file", "exiftool"}


def _scan_exiftool(exe: str, files: list[Path], include_all: bool = False) -> list[ScanResult]:
    cmd = [exe, "-j", "-G1", "-a", "-s", "-charset", "utf8", *[str(f) for f in files]]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
        )
    except OSError as exc:
        raise EngineError(f"could not run exiftool: {exc}") from exc
    if proc.returncode not in (0, 1):
        raise EngineError(f"exiftool exited {proc.returncode}: {(proc.stderr or '').strip()[:300]}")
    try:
        records = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise EngineError(f"could not parse exiftool output: {exc}") from exc

    by_path: dict[str, dict] = {}
    for rec in records:
        src = rec.get("SourceFile") or ""
        if src:
            by_path[_norm_key(src)] = rec

    results: list[ScanResult] = []
    for f in files:
        rec = by_path.get(_norm_key(f))
        if rec is None:
            results.append(ScanResult(f, "exiftool", [], "exiftool returned no data"))
            continue
        findings: list[Finding] = []
        for key, value in rec.items():
            if key in ("SourceFile", "ExifToolVersion", "Error", "Warning"):
                continue
            group, sep, tag = key.partition(":")
            if not sep:
                group, tag = "", key
            if group.lower() in _SKIP_GROUPS:
                continue
            _add(findings, group, tag, value, include_all=include_all)
        results.append(ScanResult(f, "exiftool", _sorted(findings)))
    return results


def _norm_key(p: Path | str) -> str:
    try:
        return str(Path(p).resolve()).lower()
    except OSError:
        return str(p).lower()


# ── pure-Python fallback ─────────────────────────────────────────────────────

def _scan_fallback(path: Path, include_all: bool = False) -> ScanResult:
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        return _scan_image(path, include_all=include_all)
    if ext in OOXML_EXTS:
        return _scan_ooxml(path, include_all=include_all)
    if ext in PDF_EXTS:
        return _scan_pdf(path, include_all=include_all)
    return ScanResult(path, "none", [], "unsupported type — install ExifTool for full coverage")


def _scan_image(path: Path, include_all: bool = False) -> ScanResult:
    try:
        from PIL import ExifTags, Image
    except ImportError:
        return ScanResult(path, "none", [], "Pillow not installed")
    findings: list[Finding] = []
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            for tag_id, value in exif.items():
                if tag_id in (34665, 34853, 40965):  # offset pointers, parsed below
                    continue
                _add(findings, "EXIF", ExifTags.TAGS.get(tag_id, f"Tag{tag_id}"), value, include_all=include_all)
            try:
                gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
            except Exception:
                gps = {}
            for tag_id, value in gps.items():
                _add(findings, "GPS", ExifTags.GPSTAGS.get(tag_id, f"GPSTag{tag_id}"), value, include_all=include_all)
            text = getattr(im, "text", None)
            if isinstance(text, dict):
                for key, value in text.items():
                    _add(findings, "PNG", str(key), value, include_all=include_all)
    except Exception as exc:  # unreadable/truncated image never kills the batch
        return ScanResult(path, "pillow", [], f"could not read: {exc}")
    return ScanResult(path, "pillow", _sorted(findings))


def _read_zip_xml(zf: zipfile.ZipFile, name: str) -> Optional[ET.Element]:
    if name not in zf.namelist():
        return None
    try:
        return ET.fromstring(zf.read(name))
    except ET.ParseError:
        return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _scan_ooxml(path: Path, include_all: bool = False) -> ScanResult:
    findings: list[Finding] = []
    try:
        with zipfile.ZipFile(path) as zf:
            for part in ("docProps/core.xml", "docProps/app.xml"):
                root = _read_zip_xml(zf, part)
                if root is None:
                    continue
                for el in root.iter():
                    if not el.text or not el.text.strip():
                        continue
                    _add(findings, "DOC", _local(el.tag), el.text.strip(), include_all=include_all)
    except (zipfile.BadZipFile, OSError) as exc:
        return ScanResult(path, "ooxml", [], f"could not read: {exc}")
    return ScanResult(path, "ooxml", _sorted(findings))


def _scan_pdf(path: Path, include_all: bool = False) -> ScanResult:
    try:
        from pypdf import PdfReader
    except ImportError:
        return ScanResult(path, "none", [], "pypdf not installed")
    try:
        reader = PdfReader(str(path))
        meta = reader.metadata or {}
    except Exception as exc:
        return ScanResult(path, "pdf", [], f"could not read: {exc}")
    findings: list[Finding] = []
    for key, value in meta.items():
        _add(findings, "PDF", str(key).lstrip("/"), value, include_all=include_all)
    return ScanResult(path, "pdf", _sorted(findings))


# ── stripping ────────────────────────────────────────────────────────────────

@contextmanager
def _staged(target: Path) -> Iterator[Path]:
    """A temporary file beside *target* that replaces it only once it is completely written.

    The source and the target are often the same file, so nothing may be written to the target
    itself. The temporary name keeps the extension: Pillow picks the format from it.
    """
    fd, name = tempfile.mkstemp(prefix=f".{target.stem[:40]}-", suffix=target.suffix, dir=target.parent)
    os.close(fd)
    tmp = Path(name)
    try:
        yield tmp
        if target.exists():
            shutil.copymode(target, tmp)
        else:
            umask = os.umask(0o077)
            os.umask(umask)
            os.chmod(tmp, 0o666 & ~umask)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _unused(target: Path) -> Path:
    """*target*, or the first free ``name-2.ext`` beside it. Two folders may hold the same name,
    and an existing file is never ours to replace."""
    free, n = target, 2
    while os.path.lexists(free):
        free = target.with_name(f"{target.stem}-{n}{target.suffix}")
        n += 1
    return free


def _run_exiftool(exe: str, args: list[str], src: Path, target: Path) -> None:
    """Edit *target* with ExifTool, first copying *src* there when it is another file."""
    copied = target != src
    if copied:
        shutil.copy2(src, target)
    try:
        proc = subprocess.run(
            [exe, "-overwrite_original", *args, str(target)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        if proc.returncode != 0:
            raise EngineError(f"exiftool exited {proc.returncode}: {(proc.stderr or '').strip()[:300]}")
    except (OSError, EngineError) as exc:
        if copied:  # it still holds the metadata, under a name that promises otherwise
            target.unlink(missing_ok=True)
        if isinstance(exc, EngineError):
            raise
        raise EngineError(f"could not run exiftool: {exc}") from exc


def _refuse_source(src: Path, target: Path) -> None:
    if target.exists() and os.path.samefile(src, target):
        raise EngineError("the output is the source file itself; pick another folder or use in_place=True")


def strip(
    path: Path | str,
    out: Optional[Path | str] = None,
    *,
    in_place: bool = False,
    keep_dates: bool = False,
) -> StripResult:
    """Write a metadata-free copy (or clean in place). Never deletes the source."""
    src = Path(path)
    if not os.path.isfile(src):
        raise EngineError(f"not a file: {src}")
    if in_place and out is not None:
        raise EngineError("choose either in_place=True or out=<dir>, not both")
    target = src if in_place else Path(out) / src.name if out is not None else src.with_name(
        f"{src.stem}-safe{src.suffix}"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    if not in_place:
        _refuse_source(src, target)
        target = _unused(target)

    exe = find_exiftool()
    # ExifTool reads OOXML but refuses to write it ("Writing of DOCX files is not yet
    # supported"), so .docx/.xlsx/.pptx always go through the zip/XML scrubber.
    if exe and src.suffix.lower() not in OOXML_EXTS:
        return _strip_exiftool(exe, src, target, keep_dates=keep_dates)
    return _strip_fallback(src, target)


def _strip_exiftool(exe: str, src: Path, target: Path, *, keep_dates: bool) -> StripResult:
    # Orientation and the colour profile are not identity, and without them a photo turns on
    # its side or changes colour.
    args = ["-all=", "-tagsfromfile", "@", "-Orientation", "-ICC_Profile"]
    if keep_dates:
        args += ["-DateTimeOriginal", "-CreateDate"]
    _run_exiftool(exe, args, src, target)
    return StripResult(src, target, "exiftool", ["all"], "lossless")


def _strip_fallback(src: Path, target: Path) -> StripResult:
    ext = src.suffix.lower()
    if ext in IMAGE_EXTS:
        return _strip_image(src, target)
    if ext in OOXML_EXTS:
        return _strip_ooxml(src, target)
    if ext in PDF_EXTS:
        return _strip_pdf(src, target)
    raise EngineError(f"no pure-Python strip for {ext or 'this type'} — install ExifTool")


def _open_picture(im, *, first_frame_ok: bool = False) -> None:
    """Load *im*, refusing what a re-save would lose: the other pages or frames."""
    frames = getattr(im, "n_frames", 1)
    # A phone's .jpg may be an MPO: the photo, then a preview or depth map.
    if frames > 1 and not (first_frame_ok and im.format == "MPO"):
        raise EngineError(f"{frames} pages or frames; only ExifTool can keep them all — install ExifTool")
    im.load()


def _save_args(im, target: Path, **extra) -> dict:
    """Pillow drops the colour profile unless it is passed back."""
    if im.info.get("icc_profile"):
        extra["icc_profile"] = im.info["icc_profile"]
    if target.suffix.lower() in (".jpg", ".jpeg", ".jpe"):
        extra["quality"] = 95
    return extra


def _strip_image(src: Path, target: Path) -> StripResult:
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise EngineError("Pillow not installed") from exc
    try:
        with _staged(target) as tmp, Image.open(src) as im:
            _open_picture(im, first_frame_ok=True)
            save_args = _save_args(im, target)
            clean = ImageOps.exif_transpose(im)  # the tag that says "turn me" goes, so turn it
            # Some savers write back what the loader left here; only transparency is pixels.
            clean.info = {k: v for k, v in im.info.items() if k == "transparency"}
            clean.save(tmp, **save_args)
    except EngineError:
        raise
    except Exception as exc:
        raise EngineError(f"could not re-encode image: {exc}") from exc
    return StripResult(src, target, "pillow", ["exif", "xmp", "text"], "re-encoded")


_OOXML_CLEAR = _DOC_IDENTITY | {"application", "appversion", "template", "totaltime", "hyperlinkbase"}


def _strip_ooxml(src: Path, target: Path) -> StripResult:
    try:
        with _staged(target) as tmp:
            with zipfile.ZipFile(src) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    data = zin.read(item.filename)
                    if item.filename in ("docProps/core.xml", "docProps/app.xml"):
                        data = _clear_ooxml_part(data)
                    zout.writestr(item, data)
    except (zipfile.BadZipFile, OSError) as exc:
        raise EngineError(f"could not rewrite OOXML: {exc}") from exc
    return StripResult(src, target, "ooxml", sorted(_OOXML_CLEAR), "")


def _register_ooxml_ns() -> None:
    for prefix, uri in (("cp", _CORE_NS), ("dc", _DC_NS), ("dcterms", _DCTERMS_NS), ("", _APP_NS)):
        try:
            ET.register_namespace(prefix, uri)
        except ValueError:
            pass


def _clear_ooxml_fields(data: bytes, fields: set[str]) -> bytes:
    _register_ooxml_ns()
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return data
    for el in root.iter():
        if _local(el.tag).lower() in fields:
            el.text = ""
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _clear_ooxml_part(data: bytes) -> bytes:
    return _clear_ooxml_fields(data, _OOXML_CLEAR)


def _strip_pdf(src: Path, target: Path) -> StripResult:
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError as exc:
        raise EngineError("pypdf not installed") from exc
    try:
        reader = PdfReader(str(src))
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        with _staged(target) as tmp, open(tmp, "wb") as fh:
            writer.write(fh)
    except Exception as exc:
        raise EngineError(f"could not rewrite PDF: {exc}") from exc
    return StripResult(src, target, "pdf", ["document-info"], "pages copied, metadata dropped")


# ── viewer / editor (Exif Pilot parity) ─────────────────────────────────────

def read_all(paths: Iterable[Path | str], recursive: bool = False) -> list[ScanResult]:
    """Every metadata tag, not just the risky ones — the 'view' side of an EXIF editor."""
    files = collect_files(paths, recursive=recursive)
    if not files:
        return []
    exe = find_exiftool()
    if exe:
        return _scan_exiftool(exe, files, include_all=True)
    return [_scan_fallback(f, include_all=True) for f in files]


@dataclass
class SetResult:
    path: Path
    out: Path
    backend: str
    applied: list[str] = field(default_factory=list)
    note: str = ""

    def as_dict(self) -> dict:
        return {
            "path": str(self.path), "out": str(self.out),
            "backend": self.backend, "applied": self.applied, "note": self.note,
        }


def _image_tag_ids() -> dict[str, int]:
    from PIL import ExifTags

    return {name.lower(): tag_id for tag_id, name in ExifTags.TAGS.items()}


_PDF_META_KEYS = {
    "author": "/Author", "title": "/Title", "subject": "/Subject",
    "keywords": "/Keywords", "creator": "/Creator", "producer": "/Producer",
}


def _target_for(src: Path, out: Optional[Path | str], in_place: bool) -> Path:
    if in_place and out is not None:
        raise EngineError("choose either in_place=True or out=<dir>, not both")
    if in_place:
        return src
    if out is None:
        return _unused(src.with_name(f"{src.stem}-edited{src.suffix}"))
    out_path = Path(out)
    target = out_path / src.name if (os.path.isdir(out_path) or not out_path.suffix) else out_path
    target.parent.mkdir(parents=True, exist_ok=True)
    _refuse_source(src, target)
    return _unused(target)


def set_tags(
    path: Path | str,
    assignments: dict[str, str],
    *,
    out: Optional[Path | str] = None,
    in_place: bool = True,
) -> SetResult:
    """Write/replace metadata tags (Exif Pilot's edit pane), non-destructively by default."""
    src = Path(path)
    if not os.path.isfile(src):
        raise EngineError(f"not a file: {src}")
    if not assignments:
        raise EngineError("no tag assignments given")
    target = _target_for(src, out, in_place)

    exe = find_exiftool()
    # ExifTool cannot write OOXML, so those always take the zip/XML editor.
    if exe and src.suffix.lower() not in OOXML_EXTS:
        _run_exiftool(exe, [f"-{key}={value}" for key, value in assignments.items()], src, target)
        return SetResult(src, target, "exiftool", list(assignments), "lossless")

    return _set_fallback(src, target, assignments)


def _set_fallback(src: Path, target: Path, assignments: dict[str, str]) -> SetResult:
    ext = src.suffix.lower()
    if ext in IMAGE_EXTS:
        try:
            from PIL import Image
        except ImportError as exc:
            raise EngineError("Pillow not installed") from exc
        tag_ids = _image_tag_ids()
        applied: list[str] = []
        try:
            with _staged(target) as tmp, Image.open(src) as im:
                _open_picture(im)
                exif = im.getexif()
                for name, value in assignments.items():
                    tag_id = tag_ids.get(name.lower())
                    if tag_id is None:
                        continue
                    exif[tag_id] = value
                    applied.append(name)
                im.save(tmp, **_save_args(im, target, exif=exif.tobytes()))
        except EngineError:
            raise
        except Exception as exc:
            raise EngineError(f"could not write image metadata: {exc}") from exc
        return SetResult(src, target, "pillow", applied, "re-encoded")
    if ext in OOXML_EXTS:
        applied = _rewrite_ooxml(
            src, target, lambda data: _set_ooxml_fields(data, assignments)
        )
        return SetResult(src, target, "ooxml", applied, "")
    if ext in PDF_EXTS:
        _set_pdf_fields(src, target, assignments)
        return SetResult(src, target, "pdf", list(assignments), "pages copied")
    raise EngineError(f"no pure-Python editor for {ext or 'this type'} — install ExifTool")


def _rewrite_ooxml(src: Path, target: Path, transform) -> list[str]:
    applied: list[str] = []
    try:
        with _staged(target) as tmp:
            with zipfile.ZipFile(src) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    data = zin.read(item.filename)
                    if item.filename in ("docProps/core.xml", "docProps/app.xml"):
                        data, changed = transform(data)
                        applied.extend(changed)
                    zout.writestr(item, data)
    except (zipfile.BadZipFile, OSError) as exc:
        raise EngineError(f"could not rewrite OOXML: {exc}") from exc
    return sorted(set(applied))


def _set_ooxml_fields(data: bytes, assignments: dict[str, str]) -> tuple[bytes, list[str]]:
    _register_ooxml_ns()
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return data, []
    lookup = {str(key).lower(): str(value) for key, value in assignments.items()}
    changed: list[str] = []
    for el in root.iter():
        name = _local(el.tag).lower()
        if name in lookup:
            el.text = lookup[name]
            changed.append(name)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), changed


def _set_pdf_fields(src: Path, target: Path, assignments: dict[str, str]) -> None:
    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError as exc:
        raise EngineError("pypdf not installed") from exc
    try:
        reader = PdfReader(str(src))
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        writer.add_metadata({
            _PDF_META_KEYS.get(key.lower(), f"/{key}"): str(value)
            for key, value in assignments.items()
        })
        with _staged(target) as tmp, open(tmp, "wb") as fh:
            writer.write(fh)
    except Exception as exc:
        raise EngineError(f"could not write PDF metadata: {exc}") from exc


def copy_tags(source: Path | str, destination: Path | str, *, in_place: bool = True) -> SetResult:
    """Copy every tag from *source* onto *destination* (Exif Pilot's copy pane)."""
    src, dst = Path(source), Path(destination)
    if not os.path.isfile(src) or not os.path.isfile(dst):
        raise EngineError("source and destination must both be files")
    exe = find_exiftool()
    if exe and dst.suffix.lower() not in OOXML_EXTS:
        target = _target_for(dst, None, in_place)
        _run_exiftool(exe, ["-TagsFromFile", str(src), "-all:all"], dst, target)
        return SetResult(src, target, "exiftool", ["all"], "copied")
    findings = read_all([src])[0].findings
    assignments = {finding.tag: finding.value for finding in findings}
    return set_tags(dst, assignments, in_place=in_place)


# ── selective erase (ExifEraser parity) ─────────────────────────────────────

ERASE_GROUPS: dict[str, list[str]] = {
    "all": ["-all="],
    "gps": [
        "-gps:all=", "-xmp:GPSLatitude=", "-xmp:GPSLongitude=", "-xmp:GPSAltitude=",
        "-xmp:GPSPosition=", "-xmp:GPSImgDirection=", "-xmp:GPSTimeStamp=", "-xmp:GPSDateStamp=",
    ],
    "exif": ["-exif:all="],
    "xmp": ["-xmp:all="],
    "author": [
        "-Artist=", "-Copyright=", "-XPAuthor=", "-Creator=", "-Author=",
        "-LastModifiedBy=", "-Company=", "-Manager=", "-By-line=", "-Credit=",
        "-OwnerName=", "-CameraOwnerName=", "-BodySerialNumber=", "-SerialNumber=",
    ],
    "dates": ["-DateTimeOriginal=", "-CreateDate=", "-ModifyDate="],
}

_ERASE_AUTHOR_FIELDS = {
    "creator", "lastmodifiedby", "author", "company", "manager", "owner",
    "copyright", "byline", "credit",
}
_ERASE_IMAGE_TAGS = {
    "artist", "copyright", "ownername", "cameraownername", "bodyserialnumber",
    "serialnumber", "lensserialnumber", "usercomment",
}


def erase(
    path: Path | str,
    groups: Iterable[str] = ("all",),
    *,
    out: Optional[Path | str] = None,
    in_place: bool = False,
) -> StripResult:
    """Erase one or more metadata families (ExifEraser), defaulting to a copy."""
    src = Path(path)
    if not os.path.isfile(src):
        raise EngineError(f"not a file: {src}")
    selected = [group.lower() for group in groups]
    unknown = [group for group in selected if group not in ERASE_GROUPS]
    if unknown:
        raise EngineError(f"unknown group(s): {', '.join(unknown)} (use {', '.join(ERASE_GROUPS)})")
    target = _target_for(src, out, in_place)

    exe = find_exiftool()
    if exe and src.suffix.lower() not in OOXML_EXTS:
        if "all" in selected:
            return _strip_exiftool(exe, src, target, keep_dates=False)
        _run_exiftool(exe, [arg for group in selected for arg in ERASE_GROUPS[group]], src, target)
        return StripResult(src, target, "exiftool", selected, "selective")

    return _erase_fallback(src, target, selected)


def _erase_fallback(src: Path, target: Path, groups: list[str]) -> StripResult:
    ext = src.suffix.lower()
    if groups == ["all"]:
        return _strip_fallback(src, target)
    if ext in OOXML_EXTS and set(groups) <= {"author"}:
        applied = _rewrite_ooxml(
            src, target, lambda data: (_clear_ooxml_fields(data, _ERASE_AUTHOR_FIELDS), sorted(_ERASE_AUTHOR_FIELDS)),
        )
        return StripResult(src, target, "ooxml", applied, "")
    if ext in IMAGE_EXTS and set(groups) <= {"author"}:
        try:
            from PIL import Image
        except ImportError as exc:
            raise EngineError("Pillow not installed") from exc
        tag_ids = _image_tag_ids()
        drop = {tag_ids[name] for name in _ERASE_IMAGE_TAGS if name in tag_ids}
        try:
            with _staged(target) as tmp, Image.open(src) as im:
                _open_picture(im)
                exif = im.getexif()
                for tag_id in list(exif.keys()):
                    if tag_id in drop:
                        del exif[tag_id]
                im.save(tmp, **_save_args(im, target, exif=exif.tobytes()))
        except EngineError:
            raise
        except Exception as exc:
            raise EngineError(f"could not erase image metadata: {exc}") from exc
        return StripResult(src, target, "pillow", sorted(_ERASE_IMAGE_TAGS), "re-encoded")
    raise EngineError("selective erase outside 'all' needs ExifTool")
