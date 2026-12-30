"""HEIC — the format the phone shoots, and three different ways it went missing.

`.heic` was listed as an image type, but no decoder was ever registered, so each
pass failed quietly in its own way: index counted it as corrupt salvage, faces
recorded "no faces", and nothing would ever revisit either answer. 969 files on
the 2026-10-23 iPhone pull, every Live Photo among them.
"""
from __future__ import annotations

import numpy as np
import pytest

from navig_explore import imaging

pillow_heif = pytest.importorskip("pillow_heif")


@pytest.fixture
def heic(tmp_path):
    """A real HEIC: 64x32, landscape, solid colour."""
    from PIL import Image

    imaging.register_heif()
    p = tmp_path / "IMG_0001.HEIC"
    Image.new("RGB", (64, 32), (200, 40, 20)).save(p, format="HEIF")
    return p


def test_a_heic_decodes_for_the_face_and_ocr_passes(heic):
    """OpenCV alone returns None for HEIC — the faces pass recorded that as 0 faces."""
    bgr = imaging.read_bgr(heic)
    assert bgr is not None, "a HEIC photo must reach the face detector"
    assert bgr.shape == (32, 64, 3) and bgr.dtype == np.uint8
    b, g, r = bgr[16, 32]
    assert r > 150 and b < 80, "channel order must be BGR, as OpenCV callers expect"


def test_a_heic_indexes_as_a_photo(heic):
    from navig_explore.vision.pipeline import _decode_one

    # _decode_one needs a preprocess callable; the decode is what is under test.
    rec = _decode_one(str(heic), lambda im: None)
    assert rec.ok, rec.reason
    assert (rec.w, rec.h) == (64, 32)


def test_without_a_decoder_heic_is_named_not_called_corrupt(heic, monkeypatch):
    """The 2026-08 lesson again: a missing codec must never inflate 'undecodable'
    as if it were salvage damage. It gets its own reason and its own count."""
    from navig_explore.vision.pipeline import _decode_one

    monkeypatch.setattr(imaging, "_registered", False)
    rec = _decode_one(str(heic), lambda im: None)
    assert not rec.ok
    assert "heif-unsupported" in rec.reason
    assert imaging.read_bgr(heic) is None, "…and faces must not pretend it decoded"


def test_ordinary_formats_are_unaffected(tmp_path):
    from PIL import Image

    p = tmp_path / "a.jpg"
    Image.new("RGB", (20, 10), (0, 0, 255)).save(p)
    bgr = imaging.read_bgr(p)
    assert bgr.shape == (10, 20, 3) and bgr[5, 10, 0] > 200, "pure blue is channel 0 in BGR"


def test_garbage_is_none_not_an_exception(tmp_path):
    p = tmp_path / "broken.heic"
    p.write_bytes(b"\x00" * 300)
    assert imaging.read_bgr(p) is None
