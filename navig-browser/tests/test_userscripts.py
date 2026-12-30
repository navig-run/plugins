"""Userscript commands against a fake browser: a real HTTP/WebSocket debug port, no Chrome."""

import asyncio
import json
import shutil
import subprocess
import threading
import urllib.request

import pytest

aiohttp = pytest.importorskip("aiohttp")
from aiohttp import web  # noqa: E402

from navig_browser import userscripts  # noqa: E402

UUID_A = "11111111-1111-1111-1111-111111111111"
UUID_B = "22222222-2222-2222-2222-222222222222"
CODE_A = "// ==UserScript==\n// @name Alpha\n// @version 1.0\n// ==/UserScript==\nvoid 0\n"


def _row(name, code, enabled=True):
    return {"meta": {"origin": "normal", "value": {"name": name, "version": "1.0", "enabled": enabled}},
            "source": {"origin": "normal", "value": code}}


class FakeBrowser:
    """Answers the debug-port calls; its "Tampermonkey" is a dict."""

    def __init__(self):
        self.store = {UUID_A: _row("Alpha", CODE_A), UUID_B: _row("Beta: two", "// beta\n", enabled=False)}
        self.obeys_toggle = True
        self.confirms_install = True
        self.extension_installed = True
        self.opened: list[str] = []
        self.closed: list[str] = []

    async def new_tab(self, request):
        url = request.query_string
        self.opened.append(url)
        if url.startswith("http://") and self.confirms_install:
            with await asyncio.to_thread(urllib.request.urlopen, url) as reply:
                code = reply.read().decode("utf-8")
            self.store["33333333-3333-3333-3333-333333333333"] = _row("Gamma", code)
        ident = str(len(self.opened))
        return web.json_response({"id": ident, "webSocketDebuggerUrl": f"ws://{request.host}/ws"})

    async def close_tab(self, request):
        self.closed.append(request.match_info["id"])
        return web.Response(text="closing")

    async def socket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            call = json.loads(message.data)
            expression = call["params"]["expression"]
            if expression == userscripts.READ_JS:
                value = self.store
            elif "modifyScriptOptions" in expression:
                sent = json.loads(expression.split("sendMessage(", 1)[1].split(", () =>", 1)[0])
                if self.obeys_toggle:
                    self.store[sent["uuid"]]["meta"]["value"]["enabled"] = sent["enabled"]
                value = ""
            else:
                value = self.extension_installed
            await ws.send_json({"id": call["id"], "result": {"result": {"value": value}}})
        return ws


@pytest.fixture
def browser():
    fake = FakeBrowser()
    app = web.Application()
    app.router.add_put("/json/new", fake.new_tab)
    app.router.add_get("/json/close/{id}", fake.close_tab)
    app.router.add_get("/ws", fake.socket)
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    runner = web.AppRunner(app)

    async def start():
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        return site._server.sockets[0].getsockname()[1]

    fake.port = asyncio.run_coroutine_threadsafe(start(), loop).result(10)
    yield fake
    asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result(10)
    loop.call_soon_threadsafe(loop.stop)


def test_list_and_the_probe_tab_is_closed(browser):
    scripts = asyncio.run(userscripts.list_scripts(browser.port))
    assert [(s["name"], s["enabled"]) for s in scripts] == [("Alpha", True), ("Beta: two", False)]
    assert len(browser.closed) == len(browser.opened) == 1


def test_missing_extension_and_dead_port_are_reported(browser):
    browser.extension_installed = False
    with pytest.raises(userscripts.UserscriptError, match="not found"):
        asyncio.run(userscripts.list_scripts(browser.port))
    assert len(browser.closed) == len(browser.opened) == len(userscripts.EXTENSION_IDS)
    with pytest.raises(userscripts.UserscriptError, match="nothing answers"):
        asyncio.run(userscripts.list_scripts(1, timeout=2))


def test_disable_is_verified_and_a_deaf_extension_is_a_failure(browser):
    assert asyncio.run(userscripts.set_enabled(browser.port, "alpha", False))["changed"]
    browser.obeys_toggle = False
    with pytest.raises(userscripts.UserscriptError, match="did not change"):
        asyncio.run(userscripts.set_enabled(browser.port, "alpha", True))


def test_selector_never_guesses():
    scripts = [{"uuid": UUID_A, "name": "a"}, {"uuid": UUID_B, "name": "same"}, {"uuid": UUID_A, "name": "same"}]
    for selector in ("2", "same", "nothing"):
        with pytest.raises(userscripts.UserscriptError):
            userscripts.find(scripts, selector)
    assert userscripts.find(scripts, "22222222")["name"] == "same"


def test_export_writes_safe_names_and_will_not_overwrite(browser, tmp_path):
    scripts = asyncio.run(userscripts.list_scripts(browser.port))
    rows = userscripts.export(scripts, tmp_path)
    assert [r["file"] for r in rows] == ["Alpha.user.js", "Beta_ two.disabled.user.js"]
    (tmp_path / "Alpha.user.js").write_text("my edit", encoding="utf-8")
    with pytest.raises(userscripts.UserscriptError, match="overwrite"):
        userscripts.export(scripts, tmp_path)
    assert (tmp_path / "Alpha.user.js").read_text(encoding="utf-8") == "my edit"
    userscripts.export(scripts, tmp_path, force=True)
    assert (tmp_path / "Alpha.user.js").read_bytes() == CODE_A.encode()


def test_install_waits_for_the_confirmation(browser, tmp_path):
    file = tmp_path / "gamma.user.js"
    file.write_text(CODE_A.replace("Alpha", "Gamma"), encoding="utf-8")
    browser.confirms_install = False
    with pytest.raises(userscripts.UserscriptError, match="not installed"):
        asyncio.run(userscripts.install(browser.port, file, wait=1))
    browser.confirms_install = True
    assert asyncio.run(userscripts.install(browser.port, file, wait=5))["changed"]
    assert asyncio.run(userscripts.install(browser.port, file))["changed"] is False


def test_install_refuses_what_tampermonkey_would_not_take(tmp_path):
    (tmp_path / "x.js").write_text(CODE_A, encoding="utf-8")
    with pytest.raises(userscripts.UserscriptError, match="user.js"):
        asyncio.run(userscripts.install(1, tmp_path / "x.js"))


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_page_scripts_run_and_leave_stored_values_behind(tmp_path):
    stub = f"""
    const store = {{'!extdb.@meta#{UUID_A}': 1, '@source#{UUID_A}': 2, '@st#{UUID_A}': 'secret', 'config': 3}};
    let sent;
    globalThis.chrome = {{storage: {{local: {{get: async () => store}}}},
      runtime: {{sendMessage: (m, cb) => {{ sent = m; cb(); }}}}}};
    (async () => {{
      const read = await eval({json.dumps(userscripts.READ_JS)});
      const answer = await eval({json.dumps(userscripts.TOGGLE_JS % '{"enabled": true}')});
      console.log(JSON.stringify({{read, answer, sent}}));
    }})();
    """
    script = tmp_path / "stub.js"
    script.write_text(stub, encoding="utf-8")
    out = json.loads(subprocess.run(["node", str(script)], capture_output=True, text=True, check=True).stdout)
    assert out == {"read": {UUID_A: {"meta": 1, "source": 2}}, "answer": "", "sent": {"enabled": True}}
