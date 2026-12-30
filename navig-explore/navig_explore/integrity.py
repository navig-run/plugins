"""Find damaged photos and videos by content, and write recovered copies elsewhere.

Two modes, one record format:

* **fast** reads the header and the end marker of an image, and decodes only the last
  seconds of a video. It catches empty, mislabelled, cut-short and unopenable files.
* **full** decodes every pixel and every frame. It also catches damage in the middle of a
  file and the flat grey band a decoder paints when scan data runs out.

A scan appends one JSON line per file to its state folder, so a killed run loses nothing and
the next run only reads files that are new or changed. Nothing here ever writes to a
scanned file.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import struct
import subprocess
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path

from navig_explore.imaging import register_heif

IMAGE_EXT = frozenset({".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".heic", ".heif"})
ISOBMFF_EXT = frozenset({".mp4", ".mov", ".m4v", ".3gp", ".3g2"})
VIDEO_EXT = ISOBMFF_EXT | frozenset(
    {".mkv", ".avi", ".mpg", ".mpeg", ".wmv", ".flv", ".webm", ".mts", ".m2ts", ".vob", ".ts",
     ".divx", ".asf", ".ogv"})
SKIP_DIRS = frozenset({".mediaexplorer", ".thumbs", ".trash", "_trash", "__macosx", "node_modules",
                       "$recycle.bin", ".git"})

#: Statuses that mean "this file is damaged".
DAMAGED = frozenset({"empty", "truncated", "bad-header", "not-media", "decode-fail", "grey-tail",
                     "unopenable", "concatenated", "unreadable"})
#: Worth a look, not proof of damage.
SUSPECT = frozenset({"flat-tail", "wrong-extension"})

_EXT_KIND = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".gif": "gif", ".bmp": "bmp",
             ".webp": "webp", ".tif": "tiff", ".tiff": "tiff", ".heic": "heic", ".heif": "heic"}
_KIND_EXT = {"jpeg": ".jpg", "png": ".png", "gif": ".gif", "bmp": ".bmp", "webp": ".webp",
             "tiff": ".tif", "heic": ".heic"}
_IMAGE_KINDS = frozenset(_KIND_EXT)
_MAGIC = (("jpeg", b"\xff\xd8\xff"), ("png", b"\x89PNG\r\n\x1a\n"), ("gif", b"GIF8"),
          ("tiff", b"II*\x00"), ("tiff", b"MM\x00*"), ("bmp", b"BM"), ("rar", b"Rar!"),
          ("zip", b"PK\x03\x04"), ("7z", b"7z\xbc\xaf\x27\x1c"), ("gzip", b"\x1f\x8b"),
          ("pdf", b"%PDF"), ("ole-document", b"\xd0\xcf\x11\xe0"), ("shortcut", b"L\x00\x00\x00"),
          ("psd", b"8BPS"), ("exe", b"MZ"), ("matroska", b"\x1a\x45\xdf\xa3"), ("html", b"<!DO"),
          ("html", b"<htm"))
_END_MARKER = {"jpeg": b"\xff\xd9", "png": b"IEND", "gif": b"\x3b"}
_TAIL = 64 * 1024
_SOI = b"\xff\xd8\xff"
_MIN_RECOVERED_PIXELS = 128 * 128  # below this an embedded JPEG is a thumbnail, not the photo
_GREY_FRACTION = 0.02  # clean libraries peak near 1%, cut-short JPEGs start around 4%


@dataclass
class Finding:
    path: str
    status: str
    kind: str = ""
    detail: str = ""
    size: int = 0
    mtime_ns: int = 0
    mode: str = "fast"


def sniff(head: bytes) -> str:
    """What the bytes say the file is, whatever its name says."""
    if head[4:8] == b"ftyp":
        return "heic" if head[8:12] in (b"heic", b"heix", b"mif1", b"heif", b"hevc", b"msf1") else "mp4"
    if head[:4] == b"RIFF":
        return "webp" if head[8:12] == b"WEBP" else "riff"
    for kind, magic in _MAGIC:
        if head.startswith(magic):
            return kind
    return "unknown"


# ── images ─────────────────────────────────────────────────────────────────────

def _end_marker_ok(path: Path, kind: str, size: int, head: bytes) -> bool:
    """False when the container is cut short. Scans the whole file before condemning it:
    carved files often carry junk sectors after a perfectly good end marker."""
    if kind == "webp":
        return size >= int.from_bytes(head[4:8], "little") + 8
    if kind == "bmp":
        return size >= int.from_bytes(head[2:6], "little")
    marker = _END_MARKER.get(kind)
    if marker is None:
        return True
    with path.open("rb") as fh:
        fh.seek(max(0, size - _TAIL))
        if marker in fh.read():
            return True
        if size <= _TAIL:
            return False
        fh.seek(0)
        previous = b""
        while chunk := fh.read(1 << 20):
            if marker in previous + chunk:
                return True
            previous = chunk[-len(marker):]
    return False


def _tail_damage(image) -> str | None:
    """``grey-tail`` / ``flat-tail`` from the bottom strip of a decoded picture."""
    width, height = image.size
    if width < 16 or height < 16:
        return None
    strip = max(4, height // 32)
    rgb = image.convert("RGB")
    nearest = 0  # Image.Resampling.NEAREST: keeps exact pixel values

    def pixels(top: int) -> list[tuple[int, int, int]]:
        part = rgb.crop((0, top, width, top + strip)).resize((min(64, width), strip), nearest)
        data = part.tobytes()
        return [tuple(data[i:i + 3]) for i in range(0, len(data), 3)]

    bottom = pixels(height - strip)
    if sum(p == (128, 128, 128) for p in bottom) / len(bottom) >= _GREY_FRACTION:
        return "grey-tail"

    def colours(sample) -> int:
        return len({(r >> 3, g >> 3, b >> 3) for r, g, b in sample})

    if colours(bottom) <= 2 and colours(pixels(height // 2 - strip // 2)) >= 32:
        return "flat-tail"
    return None


def check_image(path: Path, *, full: bool) -> tuple[str, str, str]:
    """``(status, kind, detail)`` for one image file."""
    size = path.stat().st_size
    if size == 0:
        return "empty", "", "0 bytes"
    with path.open("rb") as fh:
        head = fh.read(32)
    kind = sniff(head)
    if kind not in _IMAGE_KINDS:
        detail = f"content is {kind}"
        if size <= 256 * 1024 * 1024 and _SOI in path.read_bytes():
            detail += "; holds an embedded JPEG (try repair)"
        return "not-media", kind, detail
    if kind == "heic" and not register_heif():
        return "unchecked", kind, "no HEIC decoder (pip install pillow-heif)"
    if not _end_marker_ok(path, kind, size, head):
        return "truncated", kind, "end marker missing"

    from PIL import Image  # noqa: PLC0415

    limit, Image.MAX_IMAGE_PIXELS = Image.MAX_IMAGE_PIXELS, None  # large panoramas are legitimate
    try:
        with Image.open(path) as image:
            if full:
                image.load()
                damage = _tail_damage(image)
                if damage:
                    return damage, kind, "bottom of the picture has no real data"
    except Exception as exc:  # noqa: BLE001 - any decoder failure is the finding
        return ("decode-fail" if full else "bad-header"), kind, f"{type(exc).__name__}: {exc}"[:200]
    finally:
        Image.MAX_IMAGE_PIXELS = limit

    want = _EXT_KIND.get(path.suffix.lower())
    if want and want != kind:
        return "wrong-extension", kind, f"content is {kind}"
    return "ok", kind, ""


# ── videos ─────────────────────────────────────────────────────────────────────

def read_boxes(path: Path, limit: int = 200) -> list[tuple[str, int]]:
    """Top-level ISO-BMFF boxes as ``(type, size)``; empty when the file is not box-structured."""
    boxes: list[tuple[str, int]] = []
    total = path.stat().st_size
    with path.open("rb") as fh:
        offset = 0
        while offset < total and len(boxes) < limit:
            fh.seek(offset)
            header = fh.read(8)
            if len(header) < 8:
                break
            length = struct.unpack(">I", header[:4])[0]
            name = header[4:8].decode("latin-1")
            if not re.fullmatch(r"[A-Za-z0-9 ©\-]{4}", name):
                break
            if length == 1:  # 64-bit size
                extended = fh.read(8)
                if len(extended) < 8:
                    break
                length = struct.unpack(">Q", extended)[0]
            elif length == 0:  # runs to the end
                length = total - offset
            if length < 8:
                break
            boxes.append((name, length))
            offset += length
    return boxes


def _run(command: list[str], timeout: float) -> tuple[int, str, str]:
    done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, check=False)
    return done.returncode, done.stdout, done.stderr


def _unopenable_detail(path: Path, size: int) -> str:
    if path.suffix.lower() not in ISOBMFF_EXT:
        return "cannot be opened"
    boxes = read_boxes(path)
    names = {name for name, _ in boxes}
    payload = sum(length for name, length in boxes if name == "mdat")
    if not boxes:
        return "cannot be opened; no box structure at all"
    if "moov" in names:
        return "cannot be opened; index present, damage is elsewhere"
    if payload >= size // 2:
        return "index (moov) missing, footage intact: repairable with untrunc and a healthy file from the same camera"
    return "index (moov) missing and the footage is incomplete"


def check_video(path: Path, *, full: bool) -> tuple[str, str, str]:
    """``(status, kind, detail)`` for one video file."""
    size = path.stat().st_size
    if size == 0:
        return "empty", "", "0 bytes"
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        return "unchecked", "", "ffmpeg/ffprobe not on PATH"
    if path.suffix.lower() in ISOBMFF_EXT and sum(n == "ftyp" for n, _ in read_boxes(path)) > 1:
        return "concatenated", "mp4", "several videos fused into one file (try repair)"

    code, out, _ = _run([ffprobe, "-v", "error", "-show_entries", "stream=codec_type",
                         "-of", "csv=p=0", str(path)], 120)
    streams = out.split()
    if code != 0 or not streams:
        return "unopenable", "", _unopenable_detail(path, size)
    if "video" not in [s.strip(",") for s in streams]:
        return "not-media", "", "no video stream"

    seek = [] if full else ["-sseof", "-3"]
    timeout = max(600.0, size / 2e6) if full else 180.0
    try:
        code, _, err = _run([ffmpeg, "-v", "error", "-stats", "-nostdin", *seek, "-i", str(path),
                             "-map", "0:v:0", "-f", "null", "-"], timeout)
    except subprocess.TimeoutExpired:
        return "unchecked", "", "decode timed out"
    frames = [int(n) for n in re.findall(r"frame=\s*(\d+)", err)]
    errors = " ".join(line.strip() for line in re.split(r"[\r\n]+", err)
                      if line.strip() and not line.lstrip().startswith(("frame=", "size=")))
    # A cut-short file still reports its full duration and exits 0: frames are the evidence.
    if not frames or frames[-1] == 0:
        return "truncated", "", errors[:200] or "no frames where the video should end"
    if code != 0 or errors:
        return "decode-fail", "", errors[:200] or f"ffmpeg exit {code}"
    return "ok", "", ""


def check(path: Path, *, full: bool) -> Finding:
    """Check one image or video; never raises for a bad file."""
    path = Path(path)
    mode = "full" if full else "fast"
    try:
        stat = path.stat()
        checker = check_video if path.suffix.lower() in VIDEO_EXT else check_image
        status, kind, detail = checker(path, full=full)
        return Finding(str(path), status, kind, detail, stat.st_size, stat.st_mtime_ns, mode)
    except OSError as exc:
        gone = not path.exists()
        return Finding(str(path), "moved" if gone else "unreadable", "", str(exc)[:200], mode=mode)


# ── scan ───────────────────────────────────────────────────────────────────────

def iter_media(root: Path, types: str = "all") -> Iterator[Path]:
    wanted = {"image": IMAGE_EXT, "video": VIDEO_EXT, "all": IMAGE_EXT | VIDEO_EXT}[types]
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d.lower() not in SKIP_DIRS
                         and not Path(folder, d).is_symlink()
                         and not getattr(os.path, "isjunction", lambda _p: False)(os.path.join(folder, d)))
        for name in sorted(files):
            if name.startswith("._") or Path(name).suffix.lower() not in wanted:
                continue
            yield Path(folder, name)


def load_state(state_dir: Path) -> dict[str, Finding]:
    """The newest record per file from ``findings.jsonl`` (a half-written last line is ignored)."""
    records: dict[str, Finding] = {}
    try:
        lines = (state_dir / "findings.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return records
    for line in lines:
        try:
            finding = Finding(**json.loads(line))
        except (ValueError, TypeError):
            continue
        records[finding.path] = finding
    return records


def default_state_dir(root: Path) -> Path:
    return root / ".mediaexplorer" / "integrity"


def scan(root: Path, *, full: bool = False, state_dir: Path | None = None, types: str = "all",
         limit: int = 0, workers: int = 1, rescan: bool = False,
         progress: Callable[[int, int], None] | None = None) -> dict:
    """Scan *root* (a folder or one file). Returns counts plus every damaged or suspect file.

    ``limit`` caps the files checked by this run; files already recorded do not count, so
    repeated limited runs work through a library.
    """
    root = Path(root)
    state_dir = Path(state_dir) if state_dir else default_state_dir(root if root.is_dir() else root.parent)
    known = {} if rescan else load_state(state_dir)
    results: list[Finding] = []
    todo: list[Path] = []
    for path in ([root] if root.is_file() else iter_media(root, types)):
        old = known.get(str(path))
        if old and old.status != "unchecked" and (old.mode == "full" or not full):
            try:
                stat = path.stat()
            except OSError:
                stat = None
            if stat and (stat.st_size, stat.st_mtime_ns) == (old.size, old.mtime_ns):
                results.append(old)
                continue
        if not limit or len(todo) < limit:
            todo.append(path)
    reused = len(results)

    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "findings.jsonl").open("a", encoding="utf-8") as fh:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(check, path, full=full) for path in todo]
            try:
                for done, future in enumerate(as_completed(futures), 1):
                    finding = future.result()
                    results.append(finding)
                    fh.write(json.dumps(asdict(finding), ensure_ascii=False) + "\n")
                    fh.flush()  # survive a kill
                    if progress:
                        progress(done, len(todo))
            except KeyboardInterrupt:
                pool.shutdown(cancel_futures=True)
                raise

    counts: dict[str, int] = {}
    for finding in results:
        counts[finding.status] = counts.get(finding.status, 0) + 1
    flagged = sorted((f for f in results if f.status in DAMAGED | SUSPECT), key=lambda f: f.path)
    return {
        "root": str(root), "mode": "full" if full else "fast", "state": str(state_dir),
        "files": len(results), "checked": len(todo), "reused": reused, "counts": counts,
        "damaged": sum(1 for f in flagged if f.status in DAMAGED),
        "findings": [asdict(f) for f in flagged],
    }


# ── repair ─────────────────────────────────────────────────────────────────────

def _free_name(path: Path) -> Path:
    candidate, n = path, 2
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}-{n}{path.suffix}")
        n += 1
    return candidate


def embedded_jpeg(data: bytes) -> int | None:
    """Offset of the first embedded JPEG that decodes to a real picture, past offset 0."""
    from PIL import Image  # noqa: PLC0415

    offset, tried = data.find(_SOI, 1), 0
    while offset > 0 and tried < 8:
        try:
            with Image.open(io.BytesIO(data[offset:])) as image:
                image.load()
                if image.width * image.height >= _MIN_RECOVERED_PIXELS:
                    return offset
        except Exception:  # noqa: BLE001 - a false marker; try the next one
            pass
        offset, tried = data.find(_SOI, offset + 3), tried + 1
    return None


def mp4_starts(path: Path) -> list[int]:
    """Every offset where a plausible ``ftyp`` box begins."""
    size = path.stat().st_size
    found: set[int] = set()
    with path.open("rb") as fh:
        previous, base = b"", 0
        while chunk := fh.read(8 * 1024 * 1024):
            buffer = previous + chunk
            index = buffer.find(b"ftyp", 4)
            while index >= 0:
                box = base - len(previous) + index - 4
                length = struct.unpack(">I", buffer[index - 4:index])[0]
                if 8 <= length <= 1024 and box >= 0 and box + length <= size:
                    found.add(box)
                index = buffer.find(b"ftyp", index + 1)
            previous = buffer[-8:]
            base += len(chunk)
    return sorted(found)


def _copy_range(source: Path, start: int, end: int, target: Path) -> None:
    with source.open("rb") as src, target.open("xb") as dst:
        src.seek(start)
        left = end - start
        while left > 0 and (chunk := src.read(min(left, 8 * 1024 * 1024))):
            dst.write(chunk)
            left -= len(chunk)


def repair(source: Path, out_dir: Path, *, apply: bool = False) -> dict:
    """Recover what can be recovered from *source* into *out_dir*. The source is only read.

    Returns ``{source, action, outputs, detail}``; ``action`` is ``extract-jpeg``,
    ``split-mp4``, ``rename-copy`` or ``none``.
    """
    source, out_dir = Path(source), Path(out_dir)
    result: dict = {"source": str(source), "action": "none", "outputs": [], "detail": ""}
    suffix = source.suffix.lower()

    if suffix in VIDEO_EXT:
        starts = mp4_starts(source) if suffix in ISOBMFF_EXT else []
        ends = [*starts[1:], source.stat().st_size]
        pieces = [(a, b) for a, b in zip(starts, ends) if b - a >= 1024]
        if len(starts) < 2 or not pieces:
            finding = check(source, full=False)
            result["detail"] = f"{finding.status}: {finding.detail or 'no automatic recovery'}"
            return result
        result.update(action="split-mp4", detail=f"{len(pieces)} embedded videos")
        if not apply:
            return result
        folder = out_dir / source.stem
        folder.mkdir(parents=True, exist_ok=True)
        for number, (start, end) in enumerate(pieces, 1):
            target = _free_name(folder / f"{source.stem}_part{number:04d}{suffix}")
            _copy_range(source, start, end, target)
            if check(target, full=False).status == "ok":
                result["outputs"].append(str(target))
            else:
                target.unlink()  # our own non-playable piece, never the source
        result["detail"] += f", {len(result['outputs'])} play"
        return result

    finding = check(source, full=False)
    if finding.status == "wrong-extension":
        target = _free_name(out_dir / (source.stem + _KIND_EXT[finding.kind]))
        result.update(action="rename-copy", detail=finding.detail)
        if apply:
            out_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            result["outputs"] = [str(target)]
        return result

    data = source.read_bytes() if source.stat().st_size <= 256 * 1024 * 1024 else b""
    offset = embedded_jpeg(data)
    if offset is None:
        result["detail"] = f"{finding.status}: no embedded picture to recover"
        return result
    result.update(action="extract-jpeg", detail=f"JPEG starts at byte {offset}")
    if apply:
        out_dir.mkdir(parents=True, exist_ok=True)
        target = _free_name(out_dir / f"{source.stem}.recovered.jpg")
        with target.open("xb") as fh:
            fh.write(data[offset:])
        result["outputs"] = [str(target)]
    return result
