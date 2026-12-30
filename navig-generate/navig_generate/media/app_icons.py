"""Desktop app icon sets from vector sources — ``navig generate app-icons``.

A Tauri app ships one raster set (``32x32.png``, ``128x128.png``, ``128x128@2x.png``,
``icon.ico``, ``icon.icns``, a tray PNG) but needs more than one drawing to get it
right: a 16px frame is a simplified glyph, not the 1024px art scaled down; macOS
wants its tile on Apple's 824px grid with a shadow, Windows a near-full-bleed tile;
a tray icon has no tile at all. ``tauri icon`` takes a single source, so this
composes the set from several:

    {
      "output": "..",                      # where the raster set goes (relative to the spec)
      "sources": {
        "icon":  "app-icon.svg",           # required — Windows/Linux and every large size
        "small": "app-icon-small.svg",     # optional — frames up to small_max px
        "macos": "app-icon-macos.svg",     # optional — every icon.icns frame
        "tray":  "tray.svg"                # optional — tray PNG
      },
      "small_max": 32,
      "tray_size": 32
    }

SVGs are rendered by the app's own Tauri CLI (``tauri icon <svg> -p <sizes>``, which
uses resvg), so the pixels match what ``tauri icon`` would produce; the ICO and ICNS
are packed with Pillow and read back to prove every frame landed.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from PIL import Image

ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)
ICNS_SIZES = (16, 32, 64, 128, 256, 512, 1024)
# Every slot `iconutil` fills, as PNG payloads: 1x 16/32/64 (icp4–icp6), 128–1024, and the
# @2x pairs. Pillow's ICNS writer has no icp4–icp6, so non-Retina 16/32pt went missing.
ICNS_TYPES = (
    (b"icp4", 16), (b"icp5", 32), (b"icp6", 64), (b"ic07", 128), (b"ic08", 256),
    (b"ic09", 512), (b"ic10", 1024), (b"ic11", 32), (b"ic12", 64), (b"ic13", 256), (b"ic14", 512),
)
# The PNGs in Tauri's default bundle.icon list.
PNG_OUTPUTS = {
    "32x32.png": 32,
    "128x128.png": 128,
    "128x128@2x.png": 256,
}
SOURCE_KEYS = ("icon", "small", "macos", "tray")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

Renderer = Callable[[Path, list[int], Path], dict[int, Path]]


class IconSpecError(ValueError):
    """The spec or one of its sources is unusable — a usage error, not a crash."""


@dataclass
class IconSpec:
    root: Path
    output: Path
    sources: dict[str, Path]
    small_max: int = 32
    tray_size: int = 32

    def source_for(self, purpose: str, size: int) -> Path:
        """The drawing a frame is cut from.

        Small art wins at small sizes on every platform — macOS included: at 16px the
        tile's shape is a pixel or two, and the simplified mark is what stays legible.
        """
        if purpose == "tray" and "tray" in self.sources:
            return self.sources["tray"]
        if size <= self.small_max and "small" in self.sources:
            return self.sources["small"]
        if purpose == "macos" and "macos" in self.sources:
            return self.sources["macos"]
        return self.sources["icon"]


@dataclass
class IconSetResult:
    written: list[dict] = field(default_factory=list)

    def add(self, path: Path, frames: list[int], source: str) -> None:
        self.written.append({"file": path.name, "path": str(path), "frames": frames, "source": source})


def load_spec(spec_path: Path) -> IconSpec:
    try:
        raw = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IconSpecError(f"cannot read icon spec {spec_path}: {exc}") from exc
    root = spec_path.parent
    srcs = raw.get("sources") or {}
    unknown = sorted(set(srcs) - set(SOURCE_KEYS))
    if unknown:
        raise IconSpecError(f"unknown source key(s) {unknown}; expected {list(SOURCE_KEYS)}")
    if "icon" not in srcs:
        raise IconSpecError('the spec must name sources.icon (the main drawing)')
    sources: dict[str, Path] = {}
    for key, rel in srcs.items():
        p = (root / rel).resolve()
        if p.suffix.lower() != ".svg":
            raise IconSpecError(f"sources.{key} must be an SVG: {rel}")
        if not p.is_file():
            raise IconSpecError(f"sources.{key} does not exist: {p}")
        sources[key] = p
    return IconSpec(
        root=root,
        output=(root / raw.get("output", ".")).resolve(),
        sources=sources,
        small_max=int(raw.get("small_max", 32)),
        tray_size=int(raw.get("tray_size", 32)),
    )


def plan(spec: IconSpec) -> dict[Path, list[int]]:
    """Every (source → sizes) render the set needs, deduplicated."""
    need: dict[Path, set[int]] = {}

    def want(src: Path, size: int) -> None:
        need.setdefault(src, set()).add(size)

    for size in PNG_OUTPUTS.values():
        want(spec.source_for("png", size), size)
    for size in ICO_SIZES:
        want(spec.source_for("ico", size), size)
    for size in ICNS_SIZES:
        want(spec.source_for("macos", size), size)
    if "tray" in spec.sources:
        want(spec.sources["tray"], spec.tray_size)
    return {src: sorted(sizes) for src, sizes in need.items()}


def find_tauri_cli(start: Path) -> Path:
    """The app's own ``tauri`` CLI: ``node_modules/.bin`` on the way up from ``start``."""
    names = ("tauri.cmd", "tauri.exe", "tauri") if os.name == "nt" else ("tauri",)
    for d in (start, *start.parents):
        for name in names:
            cand = d / "node_modules" / ".bin" / name
            if cand.is_file():
                return cand
    raise IconSpecError(
        f"no Tauri CLI under node_modules/.bin above {start} — install the app's dependencies first"
    )


def tauri_renderer(cli: Path) -> Renderer:
    def render(svg: Path, sizes: list[int], workdir: Path) -> dict[int, Path]:
        out = workdir / svg.stem
        cmd = [str(cli), "icon", str(svg), "-o", str(out), "-p", ",".join(map(str, sizes))]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=300)
        got = {s: out / f"{s}x{s}.png" for s in sizes}
        missing = [s for s, p in got.items() if not p.is_file()]
        if proc.returncode != 0 or missing:
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
            raise RuntimeError(f"tauri icon failed for {svg.name} (missing {missing}): {' | '.join(tail)}")
        return got
    return render


def build(spec: IconSpec, render: Renderer, *, dry_run: bool = False) -> IconSetResult:
    from PIL import Image  # noqa: PLC0415 — Pillow is the [lab] extra

    result = IconSetResult()
    jobs = plan(spec)
    outputs: list[tuple[Path, list[int], str]] = [
        *((spec.output / name, [size], spec.source_for("png", size).name) for name, size in PNG_OUTPUTS.items()),
        (spec.output / "icon.ico", list(ICO_SIZES),
         ", ".join(sorted({spec.source_for("ico", s).name for s in ICO_SIZES}))),
        (spec.output / "icon.icns", list(ICNS_SIZES),
         ", ".join(sorted({spec.source_for("macos", s).name for s in ICNS_SIZES}))),
    ]
    if "tray" in spec.sources:
        outputs.append((spec.output / "tray-icon.png", [spec.tray_size], spec.sources["tray"].name))
    if dry_run:
        for path, frames, src in outputs:
            result.add(path, frames, src)
        return result

    with tempfile.TemporaryDirectory(prefix="navig-app-icons-") as tmp:
        frames: dict[tuple[Path, int], Path] = {}
        for src, sizes in jobs.items():
            for size, png in render(src, sizes, Path(tmp)).items():
                frames[(src, size)] = png

        def img(purpose: str, size: int) -> "Image.Image":
            im = Image.open(frames[(spec.source_for(purpose, size), size)]).convert("RGBA")
            if im.size != (size, size):
                raise RuntimeError(f"rendered frame is {im.size}, expected {size}x{size}")
            return im

        # Build and verify the whole set in a staging dir; the app's icons change only
        # once every file has proved itself, never half-way.
        stage = Path(tmp) / "_set"
        stage.mkdir()
        for name, size in PNG_OUTPUTS.items():
            img("png", size).save(stage / name, format="PNG", optimize=True)

        ico = [img("ico", s) for s in ICO_SIZES]
        ico[-1].save(stage / "icon.ico", format="ICO", sizes=[(s, s) for s in ICO_SIZES],
                     append_images=ico[:-1])
        write_icns(stage / "icon.icns", {s: img("macos", s) for s in ICNS_SIZES})

        if "tray" in spec.sources:
            shutil.copyfile(frames[(spec.sources["tray"], spec.tray_size)], stage / "tray-icon.png")

        _verify_ico(stage / "icon.ico")
        _verify_icns(stage / "icon.icns")
        spec.output.mkdir(parents=True, exist_ok=True)
        for f in stage.iterdir():
            shutil.copyfile(f, spec.output / f.name)
    for path, sizes, src in outputs:
        result.add(path, sizes, src)
    return result


def _verify_ico(path: Path) -> None:
    from PIL import Image  # noqa: PLC0415

    with Image.open(path) as im:
        got = sorted(w for w, _ in im.ico.sizes())
    if got != sorted(ICO_SIZES):
        raise RuntimeError(f"{path.name} holds {got}, expected {sorted(ICO_SIZES)}")


def write_icns(path: Path, frames: dict[int, "Image.Image"]) -> None:
    """Pack an ICNS from per-size frames: header, TOC, then one PNG per type."""
    blobs: dict[int, bytes] = {}
    for size, im in frames.items():
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        blobs[size] = buf.getvalue()
    entries = [(t, blobs[size]) for t, size in ICNS_TYPES]
    toc = b"TOC " + struct.pack(">I", 8 + 8 * len(entries)) + b"".join(
        t + struct.pack(">I", 8 + len(data)) for t, data in entries)
    body = b"".join(t + struct.pack(">I", 8 + len(data)) + data for t, data in entries)
    path.write_bytes(b"icns" + struct.pack(">I", 8 + len(toc) + len(body)) + toc + body)


def read_icns_types(path: Path) -> dict[str, tuple[int, int]]:
    """Every element type in an ICNS → the pixel size of its PNG payload."""
    data = path.read_bytes()
    if data[:4] != b"icns" or struct.unpack(">I", data[4:8])[0] != len(data):
        raise RuntimeError(f"{path.name} is not a well-formed ICNS")
    out: dict[str, tuple[int, int]] = {}
    i = 8
    while i < len(data):
        kind = data[i:i + 4].decode("latin-1")
        n = struct.unpack(">I", data[i + 4:i + 8])[0]
        payload = data[i + 8:i + n]
        if payload[:8] == PNG_SIGNATURE:
            out[kind] = struct.unpack(">II", payload[16:24])
        i += n
    return out


def _verify_icns(path: Path) -> None:
    got = read_icns_types(path)
    bad = [f"{t.decode()} ({size}px)" for t, size in ICNS_TYPES if got.get(t.decode()) != (size, size)]
    if bad:
        raise RuntimeError(f"{path.name} is missing or mis-sized: {', '.join(bad)}")
