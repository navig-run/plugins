"""`cdp inject` must say what it guarantees: this connection, not storage.

It used to answer ``persisted: true``. Measured 2026-12-10: a script injected by one
``navig cdp inject`` call did not run on the navigation made by the next ``navig cdp nav``
call — each command opens its own CDP connection, and ``add_init_script`` lives on the one
that registered it. A test then trusted the claim and read a page with the script missing.
Lenses (``navig lens add``) are the stored kind; the result points there.
"""

from __future__ import annotations

import asyncio

from navig_browser import cdp_actions


class _Page:
    url = "http://127.0.0.1/"

    async def evaluate(self, _code: str) -> None:
        return None


class _Bridge:
    def __init__(self) -> None:
        self._page = _Page()
        self.scripts: list[str] = []

    async def add_init_script(self, script: str) -> None:
        self.scripts.append(script)


def _inject(monkeypatch, script: str) -> tuple[dict, _Bridge]:
    bridge = _Bridge()

    async def fake_try_bridge(_port, *_a, **_k):
        return bridge

    async def fake_select(*_a, **_k):
        return None

    monkeypatch.setattr(cdp_actions, "_try_bridge", fake_try_bridge)
    monkeypatch.setattr(cdp_actions, "_select", fake_select)
    return asyncio.run(cdp_actions.inject_script(port=9299, script=script)), bridge


def test_a_plain_script_is_scoped_to_the_connection(monkeypatch):
    res, bridge = _inject(monkeypatch, "window.__x = 1")
    assert res["ok"] is True
    assert bridge.scripts == ["window.__x = 1"]
    assert res["persisted"] is False, res
    assert res["scope"] == "connection"
    assert "navig lens add" in res["note"]


def test_a_userscript_is_scoped_the_same_way(monkeypatch):
    src = "// ==UserScript==\n// @name t\n// @match *://*/*\n// ==/UserScript==\nwindow.__y = 1\n"
    res, _ = _inject(monkeypatch, src)
    assert res["ok"] is True, res
    assert res["persisted"] is False
    assert res["scope"] == "connection"


def test_a_bare_file_path_is_refused_with_the_at_prefix_named(tmp_path, monkeypatch):
    """A path without `@` used to be evaluated as JavaScript inside the page."""
    from typer.testing import CliRunner

    from navig_browser.commands import cdp as cdp_cmd

    called: list[str] = []

    async def must_not_run(*_a, **_k):
        called.append("inject")
        return {"ok": True}

    monkeypatch.setattr(cdp_actions, "inject_script", must_not_run)
    f = tmp_path / "stub.js"
    f.write_text("window.__z = 1", encoding="utf-8")
    res = CliRunner().invoke(cdp_cmd.cdp_app, ["inject", str(f), "--yes", "--port", "9299"])
    assert res.exit_code == 1, res.output
    # Rich wraps the line at the terminal width (mid-word for a long path): compare without
    # whitespace so the assertion does not depend on COLUMNS.
    compact = "".join(res.output.split())
    assert "passitas@" in compact and "".join(str(f).split()) in compact, res.output
    assert called == []
