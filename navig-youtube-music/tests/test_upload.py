"""Uploads: policy gate, provenance refusal and the CDP file-chooser flow (hermetic)."""

from __future__ import annotations

import json

import pytest

from navig_youtube_music import download as downloadmod
from navig_youtube_music import upload as uploadmod
from navig_youtube_music.errors import MusicError

from fakes import FakeNativeApi  # noqa: F401  (keeps the shared fake importable/cycled)


class FakeUploadSession:
    """The smallest CDP surface the upload flow uses; scripted, never touches the app."""

    def __init__(self, *, page_text: str = "", rows: list[str] | None = None,
                 chooser: bool = True, menu_item: bool = True) -> None:
        self.page_text = page_text
        self.rows = rows or []
        self.chooser = chooser
        self.menu_item = menu_item
        self.calls: list[tuple[str, dict]] = []
        self.navigations: list[dict] = []
        self.files: list[str] = []
        self.poll = 0

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def verify_page(self):
        return {"ready": True}

    def call(self, method, params=None):
        self.calls.append((method, params or {}))
        return {}

    def evaluate(self, expression, *, await_promise=True):
        if "ytmusic-responsive-list-item-renderer" in expression:
            return self.rows
        if "innerText" in expression:
            self.poll += 1
            return self.page_text
        if "Open avatar menu" in expression:
            return True
        return True

    def wait_for_js(self, expression, *, timeout=12.0, interval=0.35):
        if "Upload music" in expression:
            return {"x": 10.0, "y": 20.0} if self.menu_item else None
        return True

    def mouse_click(self, x, y):
        return None

    def wait_event(self, method, *, timeout=10.0):
        if method != "Page.fileChooserOpened" or not self.chooser:
            return None
        return {"method": method, "params": {"backendNodeId": 4242, "mode": "selectMultiple"}}

    def set_file_input_files(self, files, *, backend_node_id):
        self.files = list(files)
        return {"ok": True, "backend_node_id": backend_node_id}

    def dispatch_navigation(self, endpoint):
        self.navigations.append(endpoint)
        return {"ok": True}


def _make_mp3(tmp_path, name="owned.mp3", sidecar=False):
    path = tmp_path / name
    path.write_bytes(b"ID3fake-audio")
    if sidecar:
        downloadmod._write_sidecar(
            path, {"schema_version": "1.0", "source": {"kind": "ytm-download", "video_id": "x"}}
        )
    return path


def _fake_probe(monkeypatch, title="Own Song", artist="Me"):
    def probe(_path):
        return {
            "path": str(_path),
            "bytes": 12,
            "sha256": "cafe",
            "format_name": "mp3",
            "duration_seconds": 3.0,
            "codec": "mp3",
            "sample_rate": 44100,
            "channels": 2,
            "tags": {"title": title, "artist": artist},
            "has_cover": False,
            "provenance": "ffprobe",
        }

    monkeypatch.setattr(downloadmod, "probe_audio", probe)


def test_expand_paths_accepts_a_directory_and_filters_containers(tmp_path):
    _make_mp3(tmp_path)
    (tmp_path / "notes.txt").write_text("ignored", encoding="utf-8")
    files = uploadmod.expand_paths([str(tmp_path)])
    assert [path.name for path in files] == ["owned.mp3"]


def test_expand_paths_rejects_a_missing_path(tmp_path):
    with pytest.raises(MusicError) as caught:
        uploadmod.expand_paths([str(tmp_path / "missing")])
    assert caught.value.code == "FILE_NOT_FOUND"


def test_upload_requires_ownership_attestation(tmp_path, monkeypatch):
    _fake_probe(monkeypatch)
    path = _make_mp3(tmp_path)
    with pytest.raises(MusicError) as caught:
        uploadmod.assert_uploadable([path], owned=False, assume_yes=True)
    assert caught.value.code == "UPLOAD_REFUSED"


def test_upload_requires_yes_confirmation(tmp_path, monkeypatch):
    _fake_probe(monkeypatch)
    path = _make_mp3(tmp_path)
    with pytest.raises(MusicError) as caught:
        uploadmod.assert_uploadable([path], owned=True, assume_yes=False)
    assert caught.value.code == "DESTRUCTIVE_CONFIRMATION_REQUIRED"


def test_upload_refuses_files_navig_downloaded(tmp_path, monkeypatch):
    _fake_probe(monkeypatch)
    path = _make_mp3(tmp_path, sidecar=True)
    with pytest.raises(MusicError) as caught:
        uploadmod.assert_uploadable([path], owned=True, assume_yes=True)
    assert caught.value.code == "UPLOAD_REFUSED"
    assert "ytm-download" in json.dumps(caught.value.details)


def test_upload_flow_injects_files_and_reports_added_when_the_library_shows_them(
    tmp_path, monkeypatch
):
    _fake_probe(monkeypatch)
    path = _make_mp3(tmp_path)
    checked = uploadmod.assert_uploadable([path], owned=True, assume_yes=True)
    session = FakeUploadSession(page_text="UPLOADS Own Song")
    result = uploadmod.upload_files(session, checked, wait_seconds=2.0)
    assert result["status"] == "added"
    assert result["verified"] is True
    assert session.files == [str(path.resolve())]
    assert session.navigations and session.navigations[0]["urlEndpoint"]["url"].endswith("/uploads")
    assert ("Page.setInterceptFileChooserDialog", {"enabled": True}) in session.calls
    assert ("Page.setInterceptFileChooserDialog", {"enabled": False}) in session.calls


def test_upload_flow_reports_pending_when_the_library_does_not_show_it(tmp_path, monkeypatch):
    _fake_probe(monkeypatch)
    path = _make_mp3(tmp_path)
    checked = uploadmod.assert_uploadable([path], owned=True, assume_yes=True)
    session = FakeUploadSession(page_text="UPLOADS other album")
    result = uploadmod.upload_files(session, checked, wait_seconds=0.01)
    assert result["status"] == "pending"
    assert result["verified"] is False
    assert result["complete"] is False


def test_upload_flow_reports_unavailable_when_the_chooser_never_opens(tmp_path, monkeypatch):
    _fake_probe(monkeypatch)
    path = _make_mp3(tmp_path)
    checked = uploadmod.assert_uploadable([path], owned=True, assume_yes=True)
    session = FakeUploadSession(chooser=False)
    with pytest.raises(MusicError) as caught:
        uploadmod.upload_files(session, checked, wait_seconds=0.01)
    assert caught.value.code == "UPLOAD_UNAVAILABLE"


def test_upload_flow_reports_unavailable_when_the_menu_item_is_missing(tmp_path, monkeypatch):
    _fake_probe(monkeypatch)
    path = _make_mp3(tmp_path)
    checked = uploadmod.assert_uploadable([path], owned=True, assume_yes=True)
    session = FakeUploadSession(menu_item=False)
    with pytest.raises(MusicError) as caught:
        uploadmod.upload_files(session, checked, wait_seconds=0.01)
    assert caught.value.code == "UPLOAD_UNAVAILABLE"
    # The interception must still be turned off when the flow fails.
    assert ("Page.setInterceptFileChooserDialog", {"enabled": False}) in session.calls


def test_unsupported_container_is_rejected_before_the_ui(tmp_path, monkeypatch):
    _fake_probe(monkeypatch)
    path = tmp_path / "song.webm"
    path.write_bytes(b"x")
    with pytest.raises(MusicError) as caught:
        uploadmod.inspect_upload_file(path)
    assert caught.value.code == "FILE_UNSUPPORTED"
