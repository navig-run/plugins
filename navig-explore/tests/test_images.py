"""`navig explore images | pdf` — metadata survives, the source is never rewritten."""

from __future__ import annotations

import random
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_explore import images
from navig_explore.commands.explore import explore_app

Image = pytest.importorskip("PIL.Image")


def _photo(path: Path) -> bytes:
    rnd = random.Random(1)
    picture = Image.frombytes("RGB", (64, 48), bytes(rnd.getrandbits(8) for _ in range(64 * 48 * 3)))
    exif = Image.Exif()
    exif[0x0132] = "2020:01:02 03:04:05"  # DateTime
    exif[0x010F] = "TestCam"
    picture.save(path, exif=exif.tobytes())
    return path.read_bytes()


def test_convert_keeps_metadata_and_never_overwrites(tmp_path: Path) -> None:
    original = _photo(tmp_path / "shot.jpg")
    out = tmp_path / "converted"
    first = images.convert(tmp_path / "shot.jpg", out, to="webp", resize="50%")
    second = images.convert(tmp_path / "shot.jpg", out, to="webp")
    assert first["output"] != second["output"]
    with Image.open(first["output"]) as written:
        assert written.size == (32, 24) and written.getexif()[0x010F] == "TestCam"
    with Image.open(images.convert(tmp_path / "shot.jpg", out, to="jpg", strip=True)["output"]) as bare:
        assert not dict(bare.getexif())
    assert (tmp_path / "shot.jpg").read_bytes() == original


def test_optimize_png_is_lossless_and_leaves_the_source(tmp_path: Path) -> None:
    Image.new("RGB", (200, 200), "red").save(tmp_path / "flat.png", compress_level=0)
    original = (tmp_path / "flat.png").read_bytes()
    result = images.optimize(tmp_path / "flat.png", tmp_path / "optimized")
    assert result["after"] < result["before"]
    with Image.open(result["output"]) as written:
        assert written.getpixel((5, 5)) == (255, 0, 0)
    assert (tmp_path / "flat.png").read_bytes() == original


def test_broken_image_fails_the_command_without_leaving_output(tmp_path: Path) -> None:
    (tmp_path / "bad.jpg").write_bytes(b"not a picture")
    result = CliRunner().invoke(explore_app, ["images", "convert", str(tmp_path / "bad.jpg"), "--to", "png"])
    assert result.exit_code == 1
    assert not list(tmp_path.rglob("*.png"))


def test_pdf_from_images_merge_split(tmp_path: Path) -> None:
    pytest.importorskip("pypdf")
    for name in ("p2.png", "p10.png"):
        Image.new("RGB", (40, 40), "white").save(tmp_path / name)
    assert images.images_to_pdf(images.sources(tmp_path), tmp_path / "a.pdf") == 2
    assert images.pdf_merge([tmp_path / "a.pdf", tmp_path / "a.pdf"], tmp_path / "b.pdf") == 4
    assert len(images.pdf_split(tmp_path / "b.pdf", tmp_path / "pages")) == 4
    with pytest.raises(FileExistsError):
        images.pdf_merge([tmp_path / "a.pdf"], tmp_path / "b.pdf")
