"""A tab selector that matches nothing must fail the action, not retarget the active tab.

Review F0014: ``_select`` awaited ``CDPBridge.switch_to`` and threw its result away, so a
stale ``--tab`` or a ``--url`` substring that matched no tab let ``click`` / ``type`` /
``eval`` / ``nav`` run against whichever page was active before.
"""

from __future__ import annotations

import asyncio

import pytest

from navig_browser import cdp_actions


class _Untouchable:
    def __getattr__(self, name):
        raise AssertionError(f"the action touched the page ({name}) after a failed tab switch")


class _NoMatchBridge:
    def __init__(self) -> None:
        self._page = _Untouchable()
        self.page = self._page

    async def switch_to(self, *, index=None, url=None) -> dict:
        return {"ok": False, "error": "no tab matched the given index/url"}

    def __getattr__(self, name):
        raise AssertionError(f"the action used the bridge ({name}) after a failed tab switch")


CASES = [
    ("snapshot", {}),
    ("click", {"x": 1.0, "y": 1.0}),
    ("type_text", {"text": "hi"}),
    ("key", {"combo": "Enter"}),
    ("scroll", {"delta_y": 5.0}),
    ("eval_js", {"expression": "1 + 1"}),
]


@pytest.mark.parametrize(("verb", "kwargs"), CASES, ids=[c[0] for c in CASES])
@pytest.mark.parametrize("selector", [{"tab": 7}, {"url": "no-such-tab"}], ids=["tab", "url"])
def test_unmatched_tab_selector_fails_the_action(monkeypatch, verb, kwargs, selector):
    async def fake_try_bridge(port, tab_index=0):
        return _NoMatchBridge()

    monkeypatch.setattr(cdp_actions, "_try_bridge", fake_try_bridge)
    res = asyncio.run(getattr(cdp_actions, verb)(port=9299, **kwargs, **selector))
    assert res["ok"] is False
    assert "no tab matched" in res["error"]


def test_navigate_with_an_unmatched_select_url_never_navigates(monkeypatch):
    async def fake_try_bridge(port, tab_index=0):
        return _NoMatchBridge()

    monkeypatch.setattr(cdp_actions, "_try_bridge", fake_try_bridge)
    res = asyncio.run(cdp_actions.navigate(port=9299, url="about:blank", select_url="nope"))
    assert res["ok"] is False


def test_no_selector_means_no_switch():
    class _Bridge:
        async def switch_to(self, **kw):
            raise AssertionError("switched without a selector")

    assert asyncio.run(cdp_actions._select(_Bridge(), None, None)) is None
