"""`navig explore integrity` — damaged files are found; originals are never touched."""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_explore import integrity
from navig_explore.commands.explore import explore_app

Image = pytest.importorskip("PIL.Image")
ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg")


def _noise(width: int = 320, height: int = 240) -> "Image.Image":
    rnd = random.Random(7)
    return Image.frombytes("RGB", (width, height), bytes(rnd.getrandbits(8) for _ in range(width * height * 3)))


def _digest(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and ".mediaexplorer" not in p.parts}


@pytest.fixture
def library(tmp_path: Path) -> Path:
    root = tmp_path / "lib"
    root.mkdir()
    _noise().save(root / "good.jpg", quality=90)
    data = (root / "good.jpg").read_bytes()
    (root / "cut.jpg").write_bytes(data[: len(data) // 2])
    (root / "junk-prefix.jpg").write_bytes(b"\x00garbage\x00" * 500 + data)
    (root / "empty.jpg").write_bytes(b"")
    (root / "liar.png").write_bytes(data)
    return root


def _status(report: dict) -> dict[str, str]:
    return {Path(f["path"]).name: f["status"] for f in report["findings"]}


def test_scan_classifies_and_resumes(library: Path) -> None:
    before = _digest(library)
    report = integrity.scan(library)
    assert _status(report) == {"cut.jpg": "truncated", "junk-prefix.jpg": "not-media",
                               "empty.jpg": "empty", "liar.png": "wrong-extension"}
    assert report["damaged"] == 3 and report["checked"] == 5
    again = integrity.scan(library)
    assert again["checked"] == 0 and again["reused"] == 5 and again["damaged"] == 3
    assert integrity.scan(library, full=True)["checked"] == 5  # a fast pass does not satisfy full
    assert _digest(library) == before


def test_full_decode_finds_the_grey_band(tmp_path: Path) -> None:
    picture = _noise()
    picture.paste((128, 128, 128), (0, 200, 320, 240))
    picture.save(tmp_path / "grey.png")
    assert integrity.check(tmp_path / "grey.png", full=False).status == "ok"
    assert integrity.check(tmp_path / "grey.png", full=True).status == "grey-tail"


def test_repair_is_a_dry_run_until_applied_and_never_overwrites(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    before = _digest(library)
    dry = integrity.repair(library / "junk-prefix.jpg", out)
    assert dry["action"] == "extract-jpeg" and not out.exists()
    first = integrity.repair(library / "junk-prefix.jpg", out, apply=True)
    second = integrity.repair(library / "junk-prefix.jpg", out, apply=True)
    assert first["outputs"] != second["outputs"]
    assert integrity.check(Path(first["outputs"][0]), full=True).status == "ok"
    assert integrity.repair(library / "empty.jpg", out, apply=True)["action"] == "none"
    assert _digest(library) == before


def test_cli_exit_codes_and_json(library: Path, tmp_path: Path) -> None:
    runner = CliRunner()
    scanned = runner.invoke(explore_app, ["integrity", "scan", str(library), "--json"])
    assert scanned.exit_code == 1 and json.loads(scanned.output)["damaged"] == 3
    repaired = runner.invoke(explore_app, ["integrity", "repair", str(library), "--out", str(tmp_path / "o"), "--json"])
    assert repaired.exit_code == 0 and not (tmp_path / "o").exists()
    assert runner.invoke(explore_app, ["integrity", "scan", str(tmp_path / "nope")]).exit_code == 2


def _clip(path: Path, *, seconds: int = 4, extra: list[str] | None = None) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s=320x240:d={seconds}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", *(extra or []), str(path)], check=True)


@ffmpeg
def test_videos_cut_unopenable_and_concatenated(tmp_path: Path) -> None:
    root = tmp_path / "v"
    root.mkdir()
    _clip(root / "good.mp4", extra=["-movflags", "+faststart"])
    data = (root / "good.mp4").read_bytes()
    (root / "cut.mp4").write_bytes(data[: int(len(data) * 0.55)])
    _clip(root / "tail-index.mp4")
    tail = (root / "tail-index.mp4").read_bytes()
    (root / "no-index.mp4").write_bytes(tail[: tail.rindex(b"moov") - 4])
    (root / "fused.mp4").write_bytes(data + data)
    report = integrity.scan(root)
    status = _status(report)
    assert "good.mp4" not in status and "tail-index.mp4" not in status
    assert status["cut.mp4"] in ("truncated", "decode-fail")
    assert status["no-index.mp4"] == "unopenable"
    assert status["fused.mp4"] == "concatenated"
    fixed = integrity.repair(root / "fused.mp4", tmp_path / "out", apply=True)
    assert fixed["action"] == "split-mp4" and len(fixed["outputs"]) == 2
    assert (root / "fused.mp4").read_bytes() == data + data
    assert os.path.getsize(fixed["outputs"][0]) == len(data)
