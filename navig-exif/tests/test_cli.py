"""CLI contract tests — exit codes and machine-readable output."""
from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from navig_exif.commands.exif import exif_app

runner = CliRunner()


def _jpeg(path: Path) -> Path:
    from PIL import Image

    img = Image.new("RGB", (32, 32), (100, 20, 20))
    exif = Image.Exif()
    exif[271] = "TestMake"
    exif[272] = "TestModel"
    img.save(path, "JPEG", exif=exif.tobytes())
    return path


def test_scan_json(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "shot.jpg")
    result = runner.invoke(exif_app, ["scan", str(path), "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload[0]["findings"]
    assert payload[0]["risk"] == "medium"


def test_strip_requires_out_or_in_place(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "shot.jpg")
    result = runner.invoke(exif_app, ["strip", str(path)])
    assert result.exit_code == 2


def test_strip_writes_clean_copy(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "shot.jpg")
    out = tmp_path / "clean"
    result = runner.invoke(exif_app, ["strip", str(path), "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert (out / "shot.jpg").is_file()


def test_rules_and_status_exit_zero() -> None:
    assert runner.invoke(exif_app, ["rules"]).exit_code == 0
    assert runner.invoke(exif_app, ["status"]).exit_code == 0


def test_scan_missing_path_exits_nonzero(tmp_path: Path) -> None:
    result = runner.invoke(exif_app, ["scan", str(tmp_path / "nope.jpg")])
    assert result.exit_code != 0


def test_read_json(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "shot.jpg")
    result = runner.invoke(exif_app, ["read", str(path), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[0]["findings"]


def test_set_writes_tag(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "shot.jpg")
    result = runner.invoke(exif_app, ["set", str(path), "Artist=Bob"])
    assert result.exit_code == 0, result.output
    read_back = runner.invoke(exif_app, ["read", str(path), "--json"])
    values = {f["value"] for f in json.loads(read_back.stdout)[0]["findings"]}
    assert "Bob" in values


def test_erase_requires_out_or_in_place(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "shot.jpg")
    result = runner.invoke(exif_app, ["erase", str(path)])
    assert result.exit_code == 2


def test_erase_group_author(tmp_path: Path) -> None:
    path = _jpeg(tmp_path / "shot.jpg")
    result = runner.invoke(exif_app, ["erase", str(path), "--group", "author", "--in-place"])
    assert result.exit_code == 0, result.output


def test_export_never_replaces_a_photo(tmp_path: Path) -> None:
    path, other = _jpeg(tmp_path / "shot.jpg"), _jpeg(tmp_path / "other.jpg")
    before = path.read_bytes()
    for out in (path, other):
        assert runner.invoke(exif_app, ["export", str(path), "--out", str(out)]).exit_code != 0
        assert out.read_bytes() == before
    tags = tmp_path / "tags.json"
    for _ in range(2):  # a tag list may be refreshed
        assert runner.invoke(exif_app, ["export", str(path), "--out", str(tags)]).exit_code == 0
