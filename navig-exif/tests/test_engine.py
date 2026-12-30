"""Engine tests — run against whichever back-end this machine has."""
from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from navig_exif import engine
from navig_exif.engine import (
    EngineError,
    collect_files,
    copy_tags,
    erase,
    find_exiftool,
    read_all,
    scan,
    set_tags,
    strip,
)


def _jpeg(path: Path) -> Path:
    from PIL import Image

    img = Image.new("RGB", (32, 32), (100, 20, 20))
    exif = Image.Exif()
    exif[271] = "TestMake"   # Make
    exif[272] = "TestModel"  # Model
    img.save(path, "JPEG", exif=exif.tobytes())
    return path


def _docx(path: Path) -> Path:
    core = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties '
        'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:creator>Alice</dc:creator>"
        "<cp:lastModifiedBy>Bob</cp:lastModifiedBy>"
        "</cp:coreProperties>"
    )
    app = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Company>Acme</Company><Application>Word</Application>"
        "</Properties>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("docProps/core.xml", core)
        zf.writestr("docProps/app.xml", app)
        zf.writestr("word/document.xml", "<document/>")
    return path


def test_scan_reports_device_metadata(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "shot.jpg")
    [result] = scan([path])
    tags = {finding.tag.lower() for finding in result.findings}
    assert "make" in tags and "model" in tags
    assert result.risk == "medium"


def test_strip_removes_exif_from_copy(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "shot.jpg")
    out = tmp_path / "clean"
    result = strip(path, out=out)
    assert result.out == out / "shot.jpg"
    assert (out / "shot.jpg").is_file()
    [after] = scan([out / "shot.jpg"])
    tags = {finding.tag.lower() for finding in after.findings}
    assert "make" not in tags and "model" not in tags


def test_ooxml_author_scan_and_strip(tmp_path: Path) -> None:
    path = _docx(tmp_path / "brief.docx")
    [result] = scan([path])
    tags = {finding.tag.lower() for finding in result.findings}
    assert "creator" in tags
    assert "company" in tags

    out = tmp_path / "clean"
    strip(path, out=out)
    [after] = scan([out / "brief.docx"])
    after_tags = {finding.tag.lower() for finding in after.findings}
    assert "creator" not in after_tags
    assert "company" not in after_tags


def test_unsupported_file_is_reported_not_raised(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("hello", encoding="utf-8")
    [result] = scan([path])
    assert result.risk == "none"
    assert not result.findings


def test_pure_python_fallback_when_exiftool_is_missing(tmp_path: Path, monkeypatch) -> None:
    import navig_exif.engine as engine

    monkeypatch.setattr(engine, "find_exiftool", lambda: None)
    path = _jpeg(tmp_path / "shot.jpg")
    [result] = scan([path])
    assert result.backend == "pillow"
    tags = {finding.tag.lower() for finding in result.findings}
    assert "make" in tags and "model" in tags

    out = tmp_path / "clean"
    strip(path, out=out)
    [after] = scan([out / "shot.jpg"])
    after_tags = {finding.tag.lower() for finding in after.findings}
    assert "make" not in after_tags and "model" not in after_tags


def test_collect_files_respects_recursive(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    _jpeg(tmp_path / "a.jpg")
    _jpeg(tmp_path / "sub" / "b.jpg")
    assert len(collect_files([tmp_path], recursive=False)) == 1
    assert len(collect_files([tmp_path], recursive=True)) == 2


# ── viewer/editor parity (Exif Pilot) ───────────────────────────────────────

def test_read_all_keeps_low_risk_tags(tmp_path: Path) -> None:
    from PIL import Image

    path = _jpeg(tmp_path / "shot.jpg")
    with Image.open(path) as img:
        exif = img.getexif()
        exif[274] = 1  # Orientation — low risk, dropped by `scan`
        img.save(path, exif=exif.tobytes())

    [result] = read_all([path])
    assert "Orientation" in {finding.tag for finding in result.findings}


def test_set_tags_writes_artist(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "shot.jpg")
    result = set_tags(path, {"Artist": "Alice"}, in_place=True)
    assert "Artist" in result.applied or "artist" in {tag.lower() for tag in result.applied}

    [after] = read_all([path])
    artists = {f.value for f in after.findings if f.tag.lower() == "artist"}
    assert "Alice" in artists


def test_copy_tags_copies_make(tmp_path: Path) -> None:
    source = _jpeg(tmp_path / "source.jpg")
    destination = _jpeg(tmp_path / "destination.jpg")

    copy_tags(source, destination, in_place=True)

    [after] = read_all([destination])
    values = {f.value for f in after.findings}
    assert "TestMake" in values


def test_erase_author_group_from_docx(tmp_path: Path) -> None:
    path = _docx(tmp_path / "brief.docx")
    erase(path, ["author"], in_place=True)

    [after] = read_all([path])
    tags = {finding.tag.lower() for finding in after.findings}
    assert "creator" not in tags
    assert "company" not in tags


def test_erase_gps_group(tmp_path: Path) -> None:
    if find_exiftool() is None:
        import pytest

        pytest.skip("selective GPS erase needs ExifTool")
    path = _jpeg(tmp_path / "shot.jpg")
    set_tags(path, {"GPSLatitude": "48.8566", "GPSLatitudeRef": "N"}, in_place=True)
    erase(path, ["gps"], in_place=True)
    [after] = read_all([path])
    assert not any(finding.group.lower() == "gps" for finding in after.findings)


def test_in_place_office_strip_keeps_the_document(tmp_path: Path) -> None:
    path = _docx(tmp_path / "report.docx")
    strip(path, in_place=True)
    with zipfile.ZipFile(path) as zf:
        assert zf.read("word/document.xml") == b"<document/>"
        assert b"Alice" not in zf.read("docProps/core.xml")
    assert [p.name for p in tmp_path.iterdir()] == ["report.docx"]


@pytest.mark.parametrize("rewrite", [strip, erase, lambda p, in_place: set_tags(p, {"creator": "x"}, in_place=in_place)])
def test_a_failed_in_place_rewrite_leaves_the_original(tmp_path: Path, rewrite) -> None:
    path = tmp_path / "broken.docx"
    path.write_bytes(_docx(tmp_path / "ok.docx").read_bytes()[:200])
    before = path.read_bytes()
    with pytest.raises(EngineError):
        rewrite(path, in_place=True)
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["broken.docx", "ok.docx"]


@pytest.mark.parametrize("name", ["photo.jpg", "photo.png"])
def test_in_place_image_edits_work_without_exiftool(tmp_path: Path, monkeypatch, name: str) -> None:
    from PIL import Image

    monkeypatch.setattr(engine, "find_exiftool", lambda: None)
    path = tmp_path / name
    Image.new("RGB", (8, 8), (100, 20, 20)).save(path)
    set_tags(path, {"Artist": "Alice"}, in_place=True)
    with Image.open(path) as im:
        assert im.getexif()[315] == "Alice"
    erase(path, ["author"], in_place=True)
    with Image.open(path) as im:
        assert 315 not in im.getexif()
    set_tags(path, {"Artist": "Alice"}, in_place=True)
    strip(path, in_place=True)
    with Image.open(path) as im:
        assert not dict(im.getexif())
    assert [p.name for p in tmp_path.iterdir()] == [name]


def test_the_output_folder_may_not_be_the_source_folder(tmp_path: Path) -> None:
    path = _docx(tmp_path / "report.docx")
    before = path.read_bytes()
    with pytest.raises(EngineError, match="source file itself"):
        strip(path, out=tmp_path)
    assert path.read_bytes() == before


# ── nothing is overwritten, and a re-save keeps the picture ─────────────────

@pytest.fixture(params=["exiftool", "pillow"])
def backend(request, monkeypatch) -> str:
    if request.param == "pillow":
        monkeypatch.setattr(engine, "find_exiftool", lambda: None)
    elif not find_exiftool():
        pytest.skip("ExifTool is not installed")
    return request.param


def test_same_names_from_two_folders_get_two_files(tmp_path: Path, backend: str) -> None:
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
        _jpeg(tmp_path / folder / "shot.jpg")
    out = tmp_path / "clean"
    out.mkdir()
    (out / "shot.jpg").write_bytes(b"already here")
    written = {fn(tmp_path / f / "shot.jpg", out=out).out.name for fn in (strip, erase) for f in ("a", "b")}
    assert written == {"shot-2.jpg", "shot-3.jpg", "shot-4.jpg", "shot-5.jpg"}
    assert (out / "shot.jpg").read_bytes() == b"already here"


def test_strip_keeps_the_picture_upright_and_its_colours(tmp_path: Path, backend: str) -> None:
    from PIL import Image, ImageCms, ImageOps

    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    exif = Image.Exif()
    exif[274], exif[271] = 6, "TestMake"
    path = tmp_path / "phone.jpg"
    Image.new("RGB", (40, 20), (9, 9, 9)).save(path, exif=exif.tobytes(), icc_profile=profile)
    with Image.open(strip(path).out) as im:
        assert ImageOps.exif_transpose(im).size == (20, 40)
        assert im.info.get("icc_profile") == profile
        assert 271 not in im.getexif()


def test_pillow_refuses_what_it_would_cut(tmp_path: Path, monkeypatch) -> None:
    from PIL import Image

    monkeypatch.setattr(engine, "find_exiftool", lambda: None)
    path = tmp_path / "scan.tif"
    pages = [Image.new("L", (8, 8), n) for n in (0, 100, 200)]
    pages[0].save(path, save_all=True, append_images=pages[1:])
    before = path.read_bytes()
    for attempt in (
        lambda: strip(path, in_place=True),
        lambda: set_tags(path, {"Artist": "x"}, in_place=True),
        lambda: erase(path, ["author"], in_place=True),
    ):
        with pytest.raises(EngineError, match="3 pages"):
            attempt()
    assert path.read_bytes() == before


def test_a_failed_exiftool_run_leaves_no_unclean_copy(tmp_path: Path, monkeypatch) -> None:
    import subprocess

    monkeypatch.setattr(engine, "find_exiftool", lambda: "exiftool")
    monkeypatch.setattr(engine.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "no"))
    path = _jpeg(tmp_path / "shot.jpg")
    with pytest.raises(EngineError):
        strip(path)
    assert [p.name for p in tmp_path.iterdir()] == ["shot.jpg"]
    with pytest.raises(EngineError):
        strip(path, in_place=True)
    assert path.is_file()
