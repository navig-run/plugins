"""Tampermonkey userscripts in a browser you already run, over its debug port.

Everything goes through the extension's own pages: a tab on its options page reads its storage
and talks to it; installing serves the file on loopback and lets Tampermonkey show its own
confirmation page. No browser is started or closed, and no profile file is touched.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote

EXTENSION_IDS = (
    "dhdgffkkebhmkfjojejmpbldmpobfkfo",  # Tampermonkey (Chrome Web Store)
    "iikmkjmpaadaobahmlepeloendndfphd",  # Tampermonkey (Edge Add-ons)
    "gcalenpjmijncebpfijmoaglllgpjagf",  # Tampermonkey BETA
)

_READY_JS = "document.readyState === 'complete' ? Boolean(globalThis.chrome?.storage?.local) : null"

# Only code and metadata leave the browser: a script's stored values may hold its secrets.
READ_JS = r"""(async () => {
  const all = await chrome.storage.local.get(null);
  const out = {};
  for (const [key, value] of Object.entries(all)) {
    const m = key.match(/@(meta|source)#([0-9a-fA-F-]{36})$/);
    if (m) (out[m[2]] ||= {})[m[1]] = value;
  }
  return out;
})()"""

# Tampermonkey's own options page sends this message; it is not a documented API, which is
# why the caller reads the script back afterwards instead of trusting the answer.
TOGGLE_JS = r"""new Promise((resolve) => {
  const timer = setTimeout(() => resolve('no answer'), 5000);
  chrome.runtime.sendMessage(%s, () => {
    clearTimeout(timer);
    resolve(chrome.runtime.lastError ? chrome.runtime.lastError.message : '');
  });
})"""

_HEADER_RE = re.compile(r"^//\s*@(name|version)\s+(.+?)\s*$", re.MULTILINE)
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}


class UserscriptError(RuntimeError):
    """Something the user can act on."""


class _Tab:
    def __init__(self, ws: Any):
        self._ws, self._id = ws, 0

    async def evaluate(self, expression: str) -> Any:
        self._id += 1
        await self._ws.send_json({"id": self._id, "method": "Runtime.evaluate", "params": {
            "expression": expression, "awaitPromise": True, "returnByValue": True}})
        while True:
            reply = await self._ws.receive_json()
            if reply.get("id") == self._id:
                break
        result = reply.get("result", {})
        if "exceptionDetails" in result or "error" in reply:
            detail = result.get("exceptionDetails") or reply.get("error")
            raise UserscriptError(f"the extension page raised: {json.dumps(detail)[:300]}")
        return result.get("result", {}).get("value")


async def _new_tab(session: Any, base: str, url: str) -> dict:
    async with session.put(f"{base}/json/new?{url}") as resp:
        if resp.status != 200:
            raise UserscriptError(f"the browser would not open a tab (HTTP {resp.status})")
        return await resp.json(content_type=None)


@asynccontextmanager
async def _extension(port: int, extension_id: str | None, *, timeout: float):
    """A tab on Tampermonkey's options page; it is closed again afterwards."""
    import aiohttp  # noqa: PLC0415

    base = f"http://127.0.0.1:{port}"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=timeout)) as session:
        for ext in [extension_id] if extension_id else EXTENSION_IDS:
            try:
                info = await _new_tab(session, base, f"chrome-extension://{ext}/options.html")
            except aiohttp.ClientError as exc:
                raise UserscriptError(f"nothing answers on debug port {port}: {exc}") from None
            try:
                async with session.ws_connect(info["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                    tab = _Tab(ws)
                    ready = None
                    for _ in range(int(timeout / 0.2) or 1):
                        ready = await tab.evaluate(_READY_JS)
                        if ready is not None:
                            break
                        await asyncio.sleep(0.2)
                    if ready:
                        yield session, base, tab
                        return
            finally:
                try:
                    async with session.get(f"{base}/json/close/{info['id']}") as resp:
                        await resp.read()
                except aiohttp.ClientError:
                    pass  # closing our own tab is best-effort
    raise UserscriptError("Tampermonkey was not found in this browser (pass --extension-id if it has another id)")


def _value(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw.get("value") if isinstance(raw, dict) else None


async def _read(tab: _Tab) -> list[dict]:
    scripts = []
    for uuid, parts in (await tab.evaluate(READ_JS) or {}).items():
        meta, code = _value(parts.get("meta")), _value(parts.get("source"))
        if not isinstance(meta, dict) or not isinstance(code, str):
            continue
        scripts.append({"uuid": uuid, "name": str(meta.get("name") or ""), "version": str(meta.get("version") or ""),
                        "enabled": bool(meta.get("enabled")), "position": meta.get("position") or 0, "code": code})
    return sorted(scripts, key=lambda s: (s["position"], s["name"].lower()))


def find(scripts: list[dict], selector: str) -> dict:
    """By exact name, else by a uuid prefix of at least 8 characters. Never a guess."""
    hits = [s for s in scripts if s["name"].lower() == selector.lower()]
    if not hits and len(selector) >= 8:
        hits = [s for s in scripts if s["uuid"].lower().startswith(selector.lower())]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise UserscriptError(f"'{selector}' matches {len(hits)} scripts: use the uuid")
    raise UserscriptError(f"no script matches '{selector}'")


async def list_scripts(port: int, extension_id: str | None = None, *, timeout: float = 10.0) -> list[dict]:
    async with _extension(port, extension_id, timeout=timeout) as (_, _, tab):
        return await _read(tab)


def _file_name(name: str) -> str:
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")[:120].rstrip(" .") or "unnamed"
    return f"_{stem}" if stem.split(".")[0].upper() in _RESERVED else stem


def export(scripts: list[dict], out: Path, *, force: bool = False) -> list[dict]:
    """Write each script to ``out``. Nothing is written if any file would change unasked."""
    used: set[str] = set()
    plan = []
    for script in scripts:
        suffix = ".user.js" if script["enabled"] else ".disabled.user.js"
        name = _file_name(script["name"]) + suffix
        if name.lower() in used:
            name = f"{_file_name(script['name'])}.{script['uuid'][:8]}{suffix}"
        used.add(name.lower())
        plan.append((out / name, script))
    data = {path: script["code"].encode("utf-8") for path, script in plan}
    changed = [p.name for p, _ in plan if p.exists() and p.read_bytes() != data[p]]
    if changed and not force:
        raise UserscriptError(f"would overwrite {len(changed)} changed file(s), e.g. {changed[0]}; pass --force")
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for path, script in plan:
        path.write_bytes(data[path])
        rows.append({k: script[k] for k in ("uuid", "name", "version", "enabled")} | {"file": path.name})
    (out / "userscripts.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    return rows


async def set_enabled(port: int, selector: str, enabled: bool, extension_id: str | None = None,
                      *, timeout: float = 10.0) -> dict:
    """Turn one script on or off, and report success only once its stored state says so."""
    async with _extension(port, extension_id, timeout=timeout) as (_, _, tab):
        script = find(await _read(tab), selector)
        if script["enabled"] == enabled:
            return {"uuid": script["uuid"], "name": script["name"], "enabled": enabled, "changed": False}
        message = {"method": "modifyScriptOptions", "uuid": script["uuid"], "name": script["name"],
                   "enabled": enabled, "reload": True}
        answer = await tab.evaluate(TOGGLE_JS % json.dumps(message))
        for _ in range(15):
            now = next((s for s in await _read(tab) if s["uuid"] == script["uuid"]), None)
            if now and now["enabled"] == enabled:
                return {"uuid": script["uuid"], "name": script["name"], "enabled": enabled, "changed": True}
            await asyncio.sleep(0.2)
    reason = f" ({answer})" if answer else ""
    raise UserscriptError(f"this Tampermonkey did not change '{script['name']}'{reason}: "
                          "use its dashboard switch instead")


def _normal(code: str) -> str:
    return code.lstrip("\ufeff").replace("\r\n", "\n").rstrip()


class _OneFile:
    """Serve exactly one file on loopback for as long as the context lasts."""

    def __init__(self, name: str, body: bytes):
        path = "/" + quote(name)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if self.path.split("?")[0] != path:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}{path}"

    def __enter__(self):
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()


async def install(port: int, file: Path, extension_id: str | None = None, *, wait: float = 120.0,
                  timeout: float = 10.0) -> dict:
    """Open Tampermonkey's install page for ``file`` and wait for you to confirm it there."""
    if not file.name.endswith(".user.js"):
        raise UserscriptError("Tampermonkey only offers to install a file whose name ends in .user.js")
    body = file.read_bytes()
    code = body.decode("utf-8-sig", errors="replace")
    header = dict(_HEADER_RE.findall(code))
    if "==UserScript==" not in code or "name" not in header:
        raise UserscriptError(f"{file.name} has no ==UserScript== header with an @name")
    result = {"name": header["name"], "version": header.get("version", "")}
    async with _extension(port, extension_id, timeout=timeout) as (session, base, tab):
        if any(_normal(s["code"]) == _normal(code) for s in await _read(tab)):
            return result | {"changed": False}
        with _OneFile(file.name, body) as server:
            await _new_tab(session, base, server.url)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + wait
            while loop.time() < deadline:
                await asyncio.sleep(0.5)
                if any(_normal(s["code"]) == _normal(code) for s in await _read(tab)):
                    return result | {"changed": True}
    raise UserscriptError(f"'{header['name']}' was not installed within {wait:.0f} s: "
                          "confirm it on Tampermonkey's page in the browser, then run this again")
