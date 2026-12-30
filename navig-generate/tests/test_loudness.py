"""Loudness matching for generated sfx (navig generate loudnorm)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from navig_generate.media import loudness

MEASUREMENT = """
[Parsed_loudnorm_0 @ 000001]
{
	"input_i" : "-41.20",
	"input_tp" : "-24.03",
	"input_lra" : "1.10",
	"input_thresh" : "-51.33",
	"output_i" : "-23.10",
	"output_tp" : "-5.95",
	"output_lra" : "0.90",
	"output_thresh" : "-33.20",
	"normalization_type" : "linear",
	"target_offset" : "0.10"
}
"""


def test_parses_the_pass_one_block():
    m = loudness.parse_measurement("noise before\n" + MEASUREMENT)
    assert m == loudness.Loudness(-41.2, -24.03, 1.1, -51.33, 0.1)


def test_no_block_is_a_clear_error():
    with pytest.raises(ValueError, match="no loudnorm measurement"):
        loudness.parse_measurement("Invalid data found when processing input")


def test_pass_two_is_linear_and_feeds_back_the_measurement():
    m = loudness.parse_measurement(MEASUREMENT)
    af = loudness.pass2_filter(m, lufs=-26, true_peak=-3, trim=True, fade_start=0.85, fade_ms=150)
    assert af.startswith("silenceremove=")
    assert "I=-26:TP=-3" in af
    assert "measured_I=-41.2:measured_TP=-24.03" in af
    assert "linear=true" in af
    assert "afade=t=out:st=0.850:d=0.150" in af


def test_no_fade_and_no_trim_when_asked():
    m = loudness.parse_measurement(MEASUREMENT)
    af = loudness.pass2_filter(m, lufs=-23, true_peak=-2, trim=False, fade_start=None, fade_ms=0)
    assert "silenceremove" not in af and "afade" not in af


def test_refuses_to_overwrite_its_source(tmp_path: Path):
    if not loudness.ffmpeg_available():
        pytest.skip("ffmpeg not on PATH")
    f = tmp_path / "a.wav"
    f.write_bytes(b"")
    with pytest.raises(ValueError, match="new file"):
        loudness.normalize(f, f)


@pytest.mark.skipif(not loudness.ffmpeg_available(), reason="ffmpeg not on PATH")
def test_a_quiet_take_lands_on_target(tmp_path: Path):
    src = tmp_path / "quiet.wav"
    # 0.3 s of silence then a quiet 1 s tone — the head a provider pads, the level it picks.
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         r"aevalsrc=if(lt(t\,0.3)\,0\,0.02*sin(2*PI*660*t)):s=44100:d=1.3", str(src)],
        check=True,
    )
    out = tmp_path / "out.mp3"
    before = loudness.normalize(src, out, lufs=-24, true_peak=-3)
    after = loudness.measure(out, lufs=-24, true_peak=-3)
    assert before.integrated < -35
    assert abs(after.integrated - -24) < 1.5
    assert after.true_peak <= -2.5
    # The silent head is gone.
    assert loudness.duration_s(out) < 1.15


@pytest.mark.skipif(not loudness.ffmpeg_available(), reason="ffmpeg not on PATH")
def test_a_silent_file_says_so(tmp_path: Path):
    src = tmp_path / "silent.wav"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "anullsrc=r=44100:cl=mono:d=1", str(src)],
        check=True,
    )
    with pytest.raises(ValueError, match="silent"):
        loudness.normalize(src, tmp_path / "out.mp3")
