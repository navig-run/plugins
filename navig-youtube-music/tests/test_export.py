"""Exports: formats, checksums, and secret redaction."""

from __future__ import annotations

import csv
import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from navig_youtube_music import export as exportmod
from navig_youtube_music.errors import MusicError

from schema_check import load, schema_root, validate

SECTIONS = {
    "now_playing": {
        "id": "aaa", "title": "Song", "artists": ["Artist"], "album": "Album",
        "duration_seconds": 100, "thumbnail_url": "", "url": "", "video_type": "",
        "liked": False, "disliked": False, "provenance": "native-api:/track",
    },
    "queue": {
        "items": [{"index": 0, "video_id": "aaa", "title": "Song"}],
        "count": 1,
        "store_hooked": True,
        "provenance": "native-api:/nav/queue",
    },
    "history": {
        "source": "events", "complete": False, "observed_since": "2026-01-01T00:00:00.000Z",
        "note": "observed only",
        "entries": [{"title": "Song", "video_id": "aaa", "artists": "Artist",
                     "time_group": "", "position": 0, "provenance": "events:observed"}],
    },
}


def test_json_export_validates_and_records_provenance(tmp_path):
    out = tmp_path / "export.json"
    result = exportmod.write_export(SECTIONS, fmt="json", out=out, app_version="1.8.4")
    assert result["out"] == str(out)
    assert result["sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    report = json.loads(out.read_text(encoding="utf-8"))
    errors = validate(report, load(schema_root() / "export.schema.json"), root=schema_root())
    assert errors == []
    assert report["sections"]["history"]["complete"] is False
    assert "native-api:/track" in report["provenance"]["transports"]


def test_exports_redact_credentials_even_if_a_section_leaks_one(tmp_path):
    sections = {"app": {"token": "super-secret", "note": "Bearer abc"}}
    out = tmp_path / "redacted.json"
    exportmod.write_export(sections, fmt="json", out=out)
    text = out.read_text(encoding="utf-8")
    assert "super-secret" not in text
    assert "Bearer abc" not in text
    assert "[redacted]" in text


def test_jsonl_has_a_manifest_line_and_section_records(tmp_path):
    out = tmp_path / "export.jsonl"
    exportmod.write_export(SECTIONS, fmt="jsonl", out=out)
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["type"] == "manifest"
    assert lines[0]["schema_version"] == "1.0"
    assert {line.get("section") for line in lines[1:]} == {"now_playing", "queue", "history"}


def test_markdown_export_renders_tables(tmp_path):
    out = tmp_path / "export.md"
    exportmod.write_export(SECTIONS, fmt="markdown", out=out)
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# YouTube Music export")
    assert "| title |" in text
    assert "observed only" in text


def test_csv_export_writes_one_file_per_section(tmp_path):
    out = tmp_path / "export.csv"
    result = exportmod.write_export(SECTIONS, fmt="csv", out=out)
    paths = [Path(row["path"]) for row in result["files"]]
    assert paths and all(path.exists() for path in paths)
    queue_csv = next(path for path in paths if path.name.endswith("-queue.csv"))
    with queue_csv.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["provenance"] == "native-api:/nav/queue"


def test_zip_is_checksummed_and_verifiable(tmp_path):
    out = tmp_path / "export.zip"
    result = exportmod.write_export(SECTIONS, fmt="zip", out=out)
    assert result["checksum"] == hashlib.sha256(out.read_bytes()).hexdigest()
    with zipfile.ZipFile(out) as archive:
        names = archive.namelist()
        manifest = json.loads(archive.read("manifest.json"))
    assert "report.json" in names and "report.md" in names
    assert manifest["format"] == "navig-youtube-music-export"
    assert all(entry["sha256"] for entry in manifest["files"])
    verified = exportmod.verify_archive(out)
    assert verified["ok"] is True
    assert verified["mismatches"] == []


def test_tampered_archive_is_detected(tmp_path):
    out = tmp_path / "export.zip"
    exportmod.write_export(SECTIONS, fmt="zip", out=out)
    with zipfile.ZipFile(out) as archive:
        data = {name: archive.read(name) for name in archive.namelist()}
    data["report.json"] = b"{}"
    with zipfile.ZipFile(out, "w") as archive:
        for name, payload in data.items():
            archive.writestr(name, payload)
    assert exportmod.verify_archive(out)["ok"] is False


def test_unknown_format_is_a_typed_usage_error(tmp_path):
    with pytest.raises(MusicError) as exc:
        exportmod.write_export(SECTIONS, fmt="xml", out=tmp_path / "x")
    assert exc.value.code == "INVALID_INPUT"


def test_default_output_lives_under_the_plugin_data_dir(tmp_path):
    result = exportmod.write_export(SECTIONS, fmt="json")
    assert str(tmp_path) in result["out"]
    assert Path(result["out"]).exists()


def test_verify_archive_rejects_a_non_archive(tmp_path):
    bogus = tmp_path / "nope.zip"
    bogus.write_text("not a zip", encoding="utf-8")
    with pytest.raises(MusicError) as exc:
        exportmod.verify_archive(bogus)
    assert exc.value.code == "EXPORT_FAILED"
