"""Clearing a leftover composer draft uses the platform's Select All chord."""

from __future__ import annotations

import pytest

from navig_perplexity import driver as drv


class _Keys:
    def __init__(self) -> None:
        self.pressed: list[str] = []
        self.inserted: list[str] = []

    def press(self, key: str) -> None:
        self.pressed.append(key)

    def insert_text(self, text: str) -> None:
        self.inserted.append(text)


class _Page:
    def __init__(self) -> None:
        self.keyboard = _Keys()

    def click(self, _selector: str) -> None:
        pass


@pytest.mark.parametrize("platform, chord", [("darwin", "Meta+A"), ("win32", "Control+A"),
                                             ("linux", "Control+A")])
def test_a_left_draft_is_selected_with_the_platform_chord(monkeypatch, platform, chord):
    monkeypatch.setattr(drv.sys, "platform", platform)
    d = drv.Driver(port=1)
    page = _Page()
    d._page = page
    monkeypatch.setattr(d, "snapshot", lambda: {"composerChars": 12})

    assert d._write("new question") == {"cleared": 12}
    assert page.keyboard.pressed == [chord, "Backspace"]
    assert page.keyboard.inserted == ["new question"]
