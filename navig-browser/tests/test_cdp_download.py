"""cdp_actions.download — capture a page's file download, safely, or refuse with a reason."""

from __future__ import annotations

import asyncio
import hashlib

import pytest

from navig_browser import cdp_actions


class FakeDownload:
    def __init__(self, name: str, data: bytes = b"id,email\n1,a@b.c\n", url: str = "https://x.test/f.csv",
                 failure: str | None = None) -> None:
        self.suggested_filename = name
        self.url = url
        self._data = data
        self._failure = failure

    async def failure(self):
        return self._failure

    async def save_as(self, path):
        with open(path, "wb") as handle:
            handle.write(self._data)


class _Waiter:
    def __init__(self, download: FakeDownload | None) -> None:
        self._download = download

    @property
    def value(self):
        async def resolve():
            if self._download is None:
                raise TimeoutError("Timeout 1000ms exceeded")
            return self._download

        return resolve()


class _Expect:
    def __init__(self, waiter: _Waiter) -> None:
        self._waiter = waiter

    async def __aenter__(self):
        return self._waiter

    async def __aexit__(self, *exc):
        return False


class FakePage:
    def __init__(self, download: FakeDownload | None, click_error: Exception | None = None) -> None:
        self._download = download
        self._click_error = click_error
        self.clicked: list[str] = []
        self.timeouts: list[int] = []

    def expect_download(self, timeout):
        self.timeouts.append(timeout)
        return _Expect(_Waiter(self._download))

    async def click(self, selector, timeout=None):
        if self._click_error:
            raise self._click_error
        self.clicked.append(selector)


class FakeBridge:
    def __init__(self, download: FakeDownload | None, ref_ok: bool = True,
                 click_error: Exception | None = None) -> None:
        self._page = FakePage(download, click_error)
        self._ref_ok = ref_ok
        self.ref_clicks: list[int] = []

    async def get_a11y_snapshot_with_refs(self):
        return "", {7: {"role": "button", "name": "Download"}}

    async def click_by_ref(self, ref, ref_map):
        self.ref_clicks.append(ref)
        return {"ok": True} if self._ref_ok else {"ok": False, "error": "No a11y node"}


def _run(coro):
    return asyncio.run(coro)


def _attach(monkeypatch, bridge):
    async def fake(_port, _tab_index=0):
        return bridge

    monkeypatch.setattr(cdp_actions, "_try_bridge", fake)


def test_a_ref_and_a_selector_together_are_a_refusal():
    result = _run(cdp_actions.download(ref=3, selector="#go"))
    assert result["ok"] is False and "not both" in result["error"]


@pytest.mark.parametrize("kwargs, needle", [
    ({"selector": "  "}, "selector is empty"),
    ({"timeout": 0}, "timeout"),
    ({"max_bytes": 0}, "max_bytes"),
])
def test_bad_arguments_are_refused_before_any_browser_work(kwargs, needle):
    result = _run(cdp_actions.download(**kwargs))
    assert result["ok"] is False and needle in result["error"]


def test_no_attached_target_is_a_refusal(monkeypatch):
    async def none(_port, _tab_index=0):
        return None

    monkeypatch.setattr(cdp_actions, "_try_bridge", none)
    result = _run(cdp_actions.download(selector="#go"))
    assert result["ok"] is False and "no CDP target" in result["error"]


def test_a_selector_click_saves_the_file_with_its_size_and_hash(tmp_path, monkeypatch):
    payload = b"name,email\nCybe,x@y.z\n"
    bridge = FakeBridge(FakeDownload("people.csv", payload, url="https://x.test/a/people.csv?token=SECRET#frag"))
    _attach(monkeypatch, bridge)
    result = _run(cdp_actions.download(selector="#go", out_dir=str(tmp_path / "dl")))
    assert result["ok"] is True and result["via"] == "cdp"
    saved = tmp_path / "dl" / "people.csv"
    assert result["path"] == str(saved) and saved.read_bytes() == payload
    assert result["bytes"] == len(payload)
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()
    assert result["risky_type"] is False
    assert bridge._page.clicked == ["#go"]
    assert "SECRET" not in str(result) and result["source"] == "https://x.test/a/people.csv"


def test_a_ref_click_starts_the_download(tmp_path, monkeypatch):
    bridge = FakeBridge(FakeDownload("r.txt", b"ok"))
    _attach(monkeypatch, bridge)
    result = _run(cdp_actions.download(ref=7, out_dir=str(tmp_path)))
    assert result["ok"] is True and bridge.ref_clicks == [7]


def test_a_failed_ref_click_refuses_at_once_with_the_clicks_reason(tmp_path, monkeypatch):
    bridge = FakeBridge(FakeDownload("never.txt"), ref_ok=False)
    _attach(monkeypatch, bridge)
    result = _run(cdp_actions.download(ref=99, out_dir=str(tmp_path)))
    assert result["ok"] is False and "No a11y node" in result["error"]
    assert list(tmp_path.iterdir()) == [], "nothing may be written when the trigger failed"


def test_a_bad_selector_is_a_result_not_a_crash(tmp_path, monkeypatch):
    bridge = FakeBridge(FakeDownload("never.txt"), click_error=RuntimeError("no element matches #nope"))
    _attach(monkeypatch, bridge)
    result = _run(cdp_actions.download(selector="#nope", out_dir=str(tmp_path)))
    assert result["ok"] is False and "#nope" in result["error"]


def test_waiting_for_a_manual_download_clicks_nothing(tmp_path, monkeypatch):
    bridge = FakeBridge(FakeDownload("by-hand.pdf", b"%PDF"))
    _attach(monkeypatch, bridge)
    result = _run(cdp_actions.download(out_dir=str(tmp_path), timeout=5))
    assert result["ok"] is True and bridge._page.clicked == [] and bridge.ref_clicks == []
    assert bridge._page.timeouts == [5000]


def test_no_download_in_time_names_the_trigger(tmp_path, monkeypatch):
    bridge = FakeBridge(None)
    _attach(monkeypatch, bridge)
    clicked = _run(cdp_actions.download(selector="#go", out_dir=str(tmp_path), timeout=1))
    assert clicked["ok"] is False and "the click started none" in clicked["error"]
    manual = _run(cdp_actions.download(out_dir=str(tmp_path), timeout=1))
    assert manual["ok"] is False and "none was started" in manual["error"]


def test_a_browser_side_failure_is_reported(tmp_path, monkeypatch):
    bridge = FakeBridge(FakeDownload("x.zip", failure="NETWORK_FAILED"))
    _attach(monkeypatch, bridge)
    result = _run(cdp_actions.download(selector="#go", out_dir=str(tmp_path)))
    assert result["ok"] is False and "NETWORK_FAILED" in result["error"]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("suggested", [
    "..\\..\\evil.exe", "../../etc/passwd", "C:\\Windows\\System32\\x.dll", "/abs/path/file.txt",
    "na<me>:with*bad?chars.txt", "   ...   ", "",
])
def test_a_hostile_file_name_stays_inside_the_folder(tmp_path, monkeypatch, suggested):
    _attach(monkeypatch, FakeBridge(FakeDownload(suggested, b"x")))
    folder = tmp_path / "dl"
    result = _run(cdp_actions.download(selector="#go", out_dir=str(folder)))
    assert result["ok"] is True
    from pathlib import Path

    saved = Path(result["path"]).resolve()
    assert saved.parent == folder.resolve(), result["path"]
    assert not any(c in saved.name for c in '<>:"|?*\\/')


def test_code_bearing_types_are_saved_but_flagged(tmp_path, monkeypatch):
    _attach(monkeypatch, FakeBridge(FakeDownload("setup.exe", b"MZ")))
    result = _run(cdp_actions.download(selector="#go", out_dir=str(tmp_path)))
    assert result["ok"] is True and result["risky_type"] is True


def test_an_existing_file_is_never_overwritten(tmp_path, monkeypatch):
    (tmp_path / "report.csv").write_bytes(b"mine")
    _attach(monkeypatch, FakeBridge(FakeDownload("report.csv", b"theirs")))
    first = _run(cdp_actions.download(selector="#go", out_dir=str(tmp_path)))
    second = _run(cdp_actions.download(selector="#go", out_dir=str(tmp_path)))
    assert (tmp_path / "report.csv").read_bytes() == b"mine"
    assert first["filename"] == "report (2).csv" and second["filename"] == "report (3).csv"


def test_a_file_over_the_limit_is_deleted_and_refused(tmp_path, monkeypatch):
    _attach(monkeypatch, FakeBridge(FakeDownload("big.bin", b"x" * 2048)))
    result = _run(cdp_actions.download(selector="#go", out_dir=str(tmp_path), max_bytes=1024))
    assert result["ok"] is False and "limit" in result["error"]
    assert list(tmp_path.iterdir()) == []


def test_the_default_folder_follows_the_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "cfg"))
    _attach(monkeypatch, FakeBridge(FakeDownload("d.txt", b"d")))
    result = _run(cdp_actions.download(selector="#go"))
    assert result["ok"] is True
    from pathlib import Path

    assert Path(result["path"]).parent == tmp_path / "cfg" / "downloads"


def test_an_unusable_folder_is_a_refusal(tmp_path, monkeypatch):
    blocker = tmp_path / "file-not-dir"
    blocker.write_text("x")
    _attach(monkeypatch, FakeBridge(FakeDownload("d.txt", b"d")))
    result = _run(cdp_actions.download(selector="#go", out_dir=str(blocker / "sub")))
    assert result["ok"] is False and "cannot use" in result["error"]
