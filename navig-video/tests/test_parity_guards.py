"""``navig video parity`` guard paths that need no ffmpeg: a missing ``render`` extra and
inputs of different resolutions both end in a clean verdict, never a traceback."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
from typer.testing import CliRunner

from navig_video import parity
from navig_video.cli import _standalone_app

runner = CliRunner()


def test_missing_numpy_exits_2_with_the_render_extra_hint(tmp_path: Path, monkeypatch):
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    a.write_bytes(b"x")
    b.write_bytes(b"y")
    monkeypatch.setitem(sys.modules, "numpy", None)  # `import numpy` → ImportError
    res = runner.invoke(_standalone_app(), ["parity", str(a), str(b)])
    assert res.exit_code == 2, res.output
    assert "navig-video[render]" in res.output
    assert not isinstance(res.exception, ImportError)


def test_a_resolution_mismatch_fails_without_subtracting_frames(tmp_path: Path, monkeypatch):
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    a.write_bytes(b"x")
    b.write_bytes(b"y")
    probes = {
        a: {"duration": 1.0, "frames": 30, "width": 1920, "height": 1080, "fps": 30.0},
        b: {"duration": 1.0, "frames": 30, "width": 1280, "height": 720, "fps": 30.0},
    }
    shapes = {a: (1080, 1920, 3), b: (720, 1280, 3)}
    monkeypatch.setattr(parity, "_ffprobe", lambda p: probes[p])
    monkeypatch.setattr(parity, "_decode_rgb",
                        lambda p, want: {i: np.zeros(shapes[p], np.float32) for i in want})
    monkeypatch.setattr(parity, "_pcm_raw", lambda p: np.zeros(480, np.float32).tobytes())
    monkeypatch.setattr(parity, "_loudness", lambda p: None)

    rep = parity.compare(a, b)
    assert not rep.ok
    failed = {c["name"] for c in rep.checks if not c["ok"]}
    assert {"resolution", "pixel MAE (worst)"} <= failed, failed
    assert any(c["name"] == "audio RMS" for c in rep.checks)  # audio still checked
