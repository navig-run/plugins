"""cdp_actions.upload — attach files to a page, or refuse with a reason."""

from __future__ import annotations

import asyncio

import pytest

from navig_browser import cdp_actions


class FakePage:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []

    async def set_input_files(self, selector, files):  # noqa: ANN001 - mirrors Playwright
        self.calls.append((str(selector), list(files)))


class FakeBridge:
    def __init__(self) -> None:
        self._page = FakePage()


def _run(coro):
    return asyncio.run(coro)


async def _no_bridge(_port, _tab_index=0):
    return None


def test_upload_without_files_is_a_refusal():
    result = _run(cdp_actions.upload(paths=[]))
    assert result["ok"] is False
    assert "no files" in result["error"]


def test_upload_refuses_a_path_that_does_not_exist(tmp_path):
    result = _run(cdp_actions.upload(paths=[tmp_path / "missing.png"]))
    assert result["ok"] is False
    assert "not found" in result["error"]


def test_upload_without_an_attached_target_is_a_refusal(tmp_path, monkeypatch):
    file = tmp_path / "cover.png"
    file.write_bytes(b"png")
    monkeypatch.setattr(cdp_actions, "_try_bridge", _no_bridge)
    result = _run(cdp_actions.upload(paths=[file]))
    assert result["ok"] is False
    assert "CDP target" in result["error"]


def test_upload_attaches_every_file_to_the_selector(tmp_path, monkeypatch):
    first = tmp_path / "cover.png"
    second = tmp_path / "shot.jpg"
    first.write_bytes(b"png")
    second.write_bytes(b"jpg")
    bridge = FakeBridge()

    async def _bridge(_port, _tab_index=0):
        return bridge

    monkeypatch.setattr(cdp_actions, "_try_bridge", _bridge)
    result = _run(cdp_actions.upload(selector="input#cover", paths=[first, second]))

    assert result["ok"] is True
    assert result["files"] == [str(first.resolve()), str(second.resolve())]
    selector, files = bridge._page.calls[0]
    assert selector == "input#cover"
    assert len(files) == 2


def test_upload_requires_a_selector(tmp_path):
    file = tmp_path / "cover.png"
    file.write_bytes(b"png")
    result = _run(cdp_actions.upload(selector="", paths=[file]))
    assert result["ok"] is False
    assert "selector" in result["error"]


@pytest.mark.parametrize("as_string", [True, False])
def test_paths_accept_a_string_or_a_list(as_string, tmp_path, monkeypatch):
    """The CLI passes one path; callers pass many. Both must normalise."""
    files = [tmp_path / "one.png", tmp_path / "two.png"]
    for path in files:
        path.write_bytes(b"x")
    bridge = FakeBridge()

    async def _bridge(_port, _tab_index=0):
        return bridge

    monkeypatch.setattr(cdp_actions, "_try_bridge", _bridge)
    payload = str(files[0]) if as_string else [str(p) for p in files]
    result = _run(cdp_actions.upload(paths=payload))
    assert result["ok"] is True
    assert len(result["files"]) == (1 if as_string else 2)
