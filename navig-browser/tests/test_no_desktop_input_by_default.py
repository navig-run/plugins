"""With no browser attached, click/type/key must not drive the real desktop on their own.

They used to fall back to the OS mouse and keyboard silently: a mistyped `--port` (or a
browser that had died) sent `navig cdp type "…"` and `navig cdp key Enter` into whatever
window had focus on the operator's desktop (2026-12-10). Desktop input is now opt-in
(`--os`, MCP `desktop=true`); without it nothing is sent and the result says so.
"""

from __future__ import annotations

import asyncio

import pytest

from navig_browser import cdp_actions

PORT = 9299


class _Adapter:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def type_text(self, text):
        self.calls.append(("type", text))
        return type("R", (), {"success": True})()

    def send_keys(self, combo):
        self.calls.append(("key", combo))
        return type("R", (), {"success": True})()

    def click(self, x, y, button="left"):
        self.calls.append(("click", x, y))
        return type("R", (), {"success": True})()


@pytest.fixture
def no_browser(monkeypatch):
    adapter = _Adapter()

    async def none(*_a, **_k):
        return None

    monkeypatch.setattr(cdp_actions, "_try_bridge", none)
    monkeypatch.setattr(cdp_actions, "_os_adapter", lambda: adapter)
    return adapter


CALLS = [
    ("type_text", {"text": "uxcheck"}),
    ("key", {"combo": "Enter"}),
    ("click", {"x": 10.0, "y": 20.0}),
]


@pytest.mark.parametrize(("name", "kwargs"), CALLS, ids=[c[0] for c in CALLS])
def test_nothing_reaches_the_desktop_without_opting_in(no_browser, name, kwargs):
    res = asyncio.run(getattr(cdp_actions, name)(port=PORT, **kwargs))
    assert res["ok"] is False
    assert f"no CDP target on port {PORT}" in res["error"]
    assert "--os" in res["note"]
    assert no_browser.calls == [], "the OS keyboard/mouse must not be touched"


@pytest.mark.parametrize(("name", "kwargs"), CALLS, ids=[c[0] for c in CALLS])
def test_opting_in_still_drives_the_desktop(no_browser, name, kwargs):
    res = asyncio.run(getattr(cdp_actions, name)(port=PORT, allow_os=True, **kwargs))
    assert res["ok"] is True
    assert res["via"] == "os-automation"
    assert len(no_browser.calls) == 1
