"""VS Code-family IDE transport over CDP — attach only, loopback only, no Origin header.

Why this exists: the operator's editor is a running Chromium/Electron app with many live
agent sessions. NAVIG must attach to *that* window (never relaunch it, never widen its
security posture), read its four editor columns, activate a session tab and type into the
Claude Code chat that lives inside the tab.

The CDP handshake deliberately carries **no Origin header**: Chromium ≥136 refuses a
WebSocket handshake that has one unless the target was started with
``--remote-allow-origins``, and NAVIG must not widen a target's security to suit a client.
``navig_browser``'s Playwright path always sends Origin, so this module speaks the protocol
directly through the `websockets` client (already a core dependency) instead of adding a
second browser stack.

Hard rules, enforced in code:

* loopback only — a non-loopback WebSocket URL is refused before a socket opens;
* never send ``Browser.close`` / ``Page.close`` / ``Target.closeTarget``: disconnect only;
* identify the IDE by executable + ``/json/version`` UA + a live workbench DOM predicate —
  never by port number alone (another Chromium can hold the same port);
* read state and type text; never write files, never touch the editor's settings.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit

CDP_HTTP_TIMEOUT_S = 4.0
CDP_RECV_TIMEOUT_S = 20.0
WEBVIEW_LOAD_TIMEOUT_S = 12.0

#: Methods that would end the operator's session. Refused even if a caller asks.
FORBIDDEN_METHODS = frozenset({"Browser.close", "Page.close", "Target.closeTarget"})

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
_EXE_PRODUCTS = {
    "code.exe": "vscode",
    "code - insiders.exe": "vscode-insiders",
    "cursor.exe": "cursor",
    "kiro.exe": "kiro",
    "antigravity.exe": "antigravity",
    "vscodium.exe": "vscodium",
    "theia.exe": "theia",
}
_UA_PRODUCTS = (
    ("Cursor/", "cursor"),
    ("Kiro/", "kiro"),
    ("Antigravity/", "antigravity"),
    ("VSCodium/", "vscodium"),
    ("Code - Insiders/", "vscode-insiders"),
    ("Code/", "vscode"),
)

#: Editor-group / tab / webview layout. Group index is left to right, exactly the lane order.
LAYOUT_JS = r"""
(() => {
  const groups = [...document.querySelectorAll('.editor-group-container')];
  const groupRects = groups.map((g, i) => {
    const r = g.getBoundingClientRect();
    return { i, x: Math.round(r.x), width: Math.round(r.width), active: g.classList.contains('active') };
  });
  const groupOf = (el) => {
    // closest(): a tab strip is horizontally scrolled, so off-screen tabs report
    // negative x and any coordinate-overlap heuristic would file them under group -1.
    const g = el.closest && el.closest('.editor-group-container');
    if (g) return groups.indexOf(g);
    const r = el.getBoundingClientRect();
    let best = -1, bestW = 0;
    for (const gr of groupRects) {
      const overlap = Math.min(r.right, gr.x + gr.width) - Math.max(r.left, gr.x);
      if (overlap > bestW) { bestW = overlap; best = gr.i; }
    }
    return best;
  };
  const tabs = [...document.querySelectorAll('.tab')].map((t) => {
    const label = t.querySelector('.label-name');
    const r = t.getBoundingClientRect();
    return {
      title: (label ? label.textContent : t.textContent || '').trim(),
      group: groupOf(t),
      active: t.classList.contains('active'),
      width: Math.round(r.width),
    };
  }).filter((t) => t.width > 0);
  const frames = [...document.querySelectorAll('iframe')].map((f) => {
    const r = f.getBoundingClientRect();
    const m = String(f.src || '').match(/[?&]id=([0-9a-f-]{16,})/i);
    return {
      group: groupOf(f),
      visible: r.width > 40 && r.height > 40,
      url_id: m ? m[1] : '',
      src: String(f.src || '').slice(0, 120),
    };
  }).filter((f) => f.url_id);
  return {
    groups: groupRects,
    tabs,
    frames,
    title: document.title,
    workbench: !!document.querySelector('.monaco-workbench'),
  };
})()
"""

#: Focus the Claude message box. selectAll+delete clears any draft first (never sends).
FOCUS_COMPOSER_JS = r"""
(() => {
  const f = document.getElementById('active-frame');
  const doc = f && f.contentDocument;
  if (!doc) return { ok: false, why: 'webview content unreachable' };
  const input = doc.querySelector('div[role="textbox"][aria-label="Message input"]');
  if (!input) return { ok: false, why: 'composer not found' };
  input.focus();
  doc.execCommand('selectAll', false, null);
  doc.execCommand('delete', false, null);
  return { ok: true, focused: doc.activeElement === input, value: input.innerText };
})()
"""

READ_COMPOSER_JS = r"""
(() => {
  const f = document.getElementById('active-frame');
  const doc = f && f.contentDocument;
  if (!doc) return { reachable: false };
  const input = doc.querySelector('div[role="textbox"][aria-label="Message input"]');
  const send = doc.querySelector('button[aria-label="Send message"]');
  const body = (doc.body && doc.body.innerText) || '';
  return {
    reachable: true,
    has_composer: !!input,
    value: input ? input.innerText : '',
    send_disabled: send ? !!send.disabled : null,
    working: /Claude is working/i.test(body.slice(0, 400)),
    ready: /Ready for your input/i.test(body),
    permission: (doc.querySelector('fieldset[data-permission-mode]') || {}).getAttribute
      ? (doc.querySelector('fieldset[data-permission-mode]') || {}).getAttribute('data-permission-mode')
      : '',
  };
})()
"""

READ_SESSION_JS = r"""
(knownIds => {
  const f = document.getElementById('active-frame');
  const doc = f && f.contentDocument;
  if (!doc) return { reachable: false };
  const html = doc.documentElement.outerHTML;
  const all = new Set();
  const re = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi;
  let m;
  while ((m = re.exec(html)) !== null) { all.add(m[0]); if (all.size > 200) break; }
  const known = new Set(knownIds || []);
  const input = doc.querySelector('div[role="textbox"][aria-label="Message input"]');
  return {
    reachable: true,
    session_ids: [...all].filter((id) => known.has(id)),
    raw_ids: [...all],
    title: ((doc.body && doc.body.innerText) || '').split('\n')[0].slice(0, 120),
    has_composer: !!input,
  };
})
"""

TRANSCRIPT_TAIL_JS = r"""
(chars => {
  const f = document.getElementById('active-frame');
  const doc = f && f.contentDocument;
  if (!doc || !doc.body) return { reachable: false, text: '' };
  return { reachable: true, text: doc.body.innerText.slice(-chars) };
})
"""

READ_TITLE_JS = r"""
(() => {
  const f = document.getElementById('active-frame');
  const doc = f && f.contentDocument;
  if (!doc || !doc.body) return { reachable: false, lines: [] };
  const lines = (doc.body.innerText || '').split('\n').map((s) => s.trim()).filter(Boolean);
  return { reachable: true, lines: lines.slice(0, 4) };
})()
"""

CLICK_SEND_JS = r"""
(() => {
  const f = document.getElementById('active-frame');
  const doc = f && f.contentDocument;
  if (!doc) return { ok: false, why: 'webview content unreachable' };
  const send = doc.querySelector('button[aria-label="Send message"]');
  if (!send) return { ok: false, why: 'send button not found' };
  if (send.disabled) return { ok: false, why: 'send button disabled (empty composer?)' };
  send.click();
  return { ok: true };
})()
"""


class VSCodeError(RuntimeError):
    """Typed failure. ``code`` is the machine-readable reason the CLI/JSON envelope emits."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


class _CDP(Protocol):
    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]: ...

    def evaluate(self, expression: str, *, await_promise: bool = False) -> Any: ...


def _is_loopback_ws(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme not in ("ws", "wss"):
        return False
    if parts.scheme == "wss":
        return False  # loopback needs no TLS; a TLS CDP endpoint is out of scope
    host = (parts.hostname or "").strip("[]")
    return host in {h.strip("[]") for h in _LOOPBACK_HOSTS}


def _assert_loopback_port(port: int) -> None:
    if not isinstance(port, int) or not (1 <= port <= 65535):
        raise VSCodeError("INVALID_INPUT", f"invalid CDP port: {port!r}")


def _loopback_url(port: int, path: str) -> str:
    _assert_loopback_port(port)
    return f"http://127.0.0.1:{port}{path}"


def http_json(port: int, path: str, timeout: float = CDP_HTTP_TIMEOUT_S) -> Any:
    url = _loopback_url(port, path)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 — loopback literal
            return json.loads(response.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise VSCodeError("APP_UNRESPONSIVE", f"{url} not answering: {exc}") from exc


def parse_debug_ports(processes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pure: find ``--remote-debugging-port=N`` in process command lines.

    A port argument is a *lead*, not an identity — the caller verifies over CDP. VS Code
    passes the flag down to its renderer/utility children, so those are ignored
    (``--type=``) and one row per port survives: otherwise a single window looks like four
    and every attach is falsely AMBIGUOUS.
    """
    found: dict[int, dict[str, Any]] = {}
    for proc in processes:
        cmdline = proc.get("cmdline") or []
        if isinstance(cmdline, str):
            cmdline = cmdline.split()
        exe = str(proc.get("exe") or (cmdline[0] if cmdline else ""))
        joined = " ".join(str(part) for part in cmdline)
        if "--type=" in joined:
            continue  # renderer / utility child inherits the parent's flag
        m = re.search(r"--remote-debugging-port=(\d{2,5})", joined)
        if not m:
            continue
        port = int(m.group(1))
        pid = int(proc.get("pid") or 0)
        existing = found.get(port)
        if existing is not None and existing["pid"] and pid >= existing["pid"]:
            continue  # keep the parent (lowest pid) for a shared port
        found[port] = {
            "pid": pid,
            "port": port,
            "exe": exe,
            "product": classify_product(exe, ""),
        }
    return list(found.values())


def classify_product(exe: str = "", user_agent: str = "") -> str:
    """Best-effort product label from the executable, then the UA; '' when unknown."""
    # The exe path arrives from the operator's own machine, so `\` is normal input
    # even on the brain: Path().name would hand back the whole string and no product.
    name = str(exe or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name in _EXE_PRODUCTS:
        return _EXE_PRODUCTS[name]
    for marker, product in _UA_PRODUCTS:
        if marker in (user_agent or ""):
            return product
    if "electron" in (user_agent or "").lower():
        return "electron"
    return ""


def _process_table() -> list[dict[str, Any]]:
    try:
        import psutil
    except Exception:  # noqa: BLE001 — psutil is a core dependency, but never assume
        return []
    rows: list[dict[str, Any]] = []
    for proc in psutil.process_iter(["pid", "name", "exe", "cmdline"]):
        try:
            info = proc.info
        except Exception:  # noqa: BLE001
            continue
        if info.get("cmdline"):
            rows.append(info)
    return rows


def discover_debug_ports() -> list[dict[str, Any]]:
    """Every running process that asked for a remote debugging port (verified later)."""
    candidates = parse_debug_ports(_process_table())
    env_port = os.environ.get("NAVIG_VSCODE_CDP_PORT", "").strip()
    if env_port.isdigit():
        candidates.append(
            {"pid": 0, "port": int(env_port), "exe": "", "product": "", "source": "env"}
        )
    return candidates


class CDPSession:
    """One CDP WebSocket. No Origin header; disconnect only (never ``close``)."""

    def __init__(self, ws_url: str, *, session_factory: Callable[[str], Any] | None = None):
        if not _is_loopback_ws(ws_url):
            raise VSCodeError("INVALID_INPUT", f"refusing a non-loopback CDP endpoint: {ws_url}")
        self.ws_url = ws_url
        self._factory = session_factory
        self._ws: Any = None
        self._next_id = 0

    def __enter__(self) -> CDPSession:
        self._ws = (self._factory or _connect)(self.ws_url)
        return self

    def __exit__(self, *exc_info: object) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001 — disconnect must never raise
                pass

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if method in FORBIDDEN_METHODS:
            raise VSCodeError(
                "PERMISSION_DENIED",
                f"{method} would end the operator's editor session; NAVIG only disconnects",
            )
        if self._ws is None:
            raise VSCodeError("APP_UNRESPONSIVE", "CDP session is not open")
        self._next_id += 1
        msg_id = self._next_id
        self._ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + CDP_RECV_TIMEOUT_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise VSCodeError("APP_UNRESPONSIVE", f"CDP call timed out: {method}")
            try:
                raw = self._ws.recv(timeout=remaining)
            except TimeoutError as exc:
                raise VSCodeError("APP_UNRESPONSIVE", f"CDP call timed out: {method}") from exc
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
            if payload.get("id") != msg_id:
                continue  # an event, not our reply
            if "error" in payload:
                raise VSCodeError(
                    "CDP_NOT_VERIFIED",
                    f"CDP {method} failed: {payload['error']}",
                    {"method": method, "error": payload["error"]},
                )
            return payload.get("result") or {}

    def evaluate(self, expression: str, *, await_promise: bool = False) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": True,
            },
        )
        if result.get("exceptionDetails"):
            raise VSCodeError(
                "VERIFICATION_FAILED",
                f"in-page evaluation failed: {result['exceptionDetails'].get('text', '')}",
            )
        return (result.get("result") or {}).get("value")


def _connect(ws_url: str) -> Any:
    from websockets.sync.client import connect

    return connect(ws_url, max_size=None, open_timeout=10, close_timeout=2)


@dataclass(frozen=True)
class IDETarget:
    id: str
    title: str
    url: str
    ws_url: str
    type: str = "page"


@dataclass
class IDE:
    """An attached VS Code-family window: one verified workbench page target."""

    port: int
    pid: int
    product: str
    user_agent: str
    page: IDETarget
    session_factory: Callable[[str], Any] | None = None
    _session: CDPSession | None = field(default=None, repr=False)

    # -- attach / verify ---------------------------------------------------

    @classmethod
    def attach(
        cls,
        *,
        port: int = 0,
        expected_product: str = "",
        session_factory: Callable[[str], Any] | None = None,
    ) -> "IDE":
        candidates = discover_debug_ports()
        if port:
            _assert_loopback_port(port)
            candidates = [c for c in candidates if c["port"] == port] or [
                {"pid": 0, "port": port, "exe": "", "product": ""}
            ]
        if not candidates:
            raise VSCodeError(
                "APP_NOT_RUNNING",
                "No VS Code-family IDE is running with --remote-debugging-port. NAVIG never "
                "relaunches the editor; start it the usual way with the flag, or set "
                "NAVIG_VSCODE_CDP_PORT.",
            )
        verified: list[IDE] = []
        errors: list[str] = []
        for candidate in candidates:
            try:
                verified.append(
                    cls._verify(candidate, session_factory=session_factory)
                )
            except VSCodeError as exc:
                errors.append(f"{candidate['port']}: {exc.code} {exc.message}")
        if not verified:
            raise VSCodeError(
                "CDP_NOT_VERIFIED",
                "A debug port answered no VS Code workbench. " + "; ".join(errors[:3]),
                {"candidates": candidates},
            )
        if expected_product:
            matching = [ide for ide in verified if ide.product == expected_product]
            if not matching:
                raise VSCodeError(
                    "APP_NOT_FOUND",
                    f"No attached IDE identifies as {expected_product!r}: "
                    f"{[ide.product for ide in verified]}",
                )
            verified = matching
        if len(verified) > 1:
            raise VSCodeError(
                "AMBIGUOUS_TARGET",
                f"{len(verified)} IDE windows are attached; pass --port to choose one.",
                {"targets": [{"port": ide.port, "product": ide.product} for ide in verified]},
            )
        return verified[0]

    @classmethod
    def _verify(
        cls, candidate: dict[str, Any], *, session_factory: Callable[[str], Any] | None
    ) -> "IDE":
        port = int(candidate["port"])
        version = http_json(port, "/json/version")
        if not isinstance(version, dict) or "webSocketDebuggerUrl" not in version:
            raise VSCodeError("CDP_NOT_VERIFIED", f"127.0.0.1:{port} is not a CDP endpoint")
        user_agent = str(version.get("User-Agent") or "")
        product = str(candidate.get("product") or "") or classify_product(
            str(candidate.get("exe") or ""), user_agent
        )
        if product in ("", "electron") and "Code/" not in user_agent:
            raise VSCodeError(
                "APP_NOT_FOUND",
                f"127.0.0.1:{port} is an Electron/Chromium app, not a verified VS Code workbench",
            )
        targets = http_json(port, "/json/list")
        if not isinstance(targets, list):
            raise VSCodeError("CDP_NOT_VERIFIED", "CDP target list is not a list")
        page = _pick_workbench_page(targets)
        if page is None:
            raise VSCodeError(
                "CDP_NOT_VERIFIED",
                "no workbench page target among the CDP targets",
                {"titles": [str(t.get("title") or "") for t in targets][:10]},
            )
        ide = cls(
            port=port,
            pid=int(candidate.get("pid") or 0),
            product=product,
            user_agent=user_agent,
            page=page,
            session_factory=session_factory,
        )
        probe = ide.evaluate("!!document.querySelector('.monaco-workbench')")
        if not probe:
            raise VSCodeError(
                "CDP_NOT_VERIFIED",
                "the page target is not a rendered VS Code workbench",
                {"title": page.title},
            )
        return ide

    # -- workbench ---------------------------------------------------------

    def _session_for(self, ws_url: str) -> CDPSession:
        return CDPSession(ws_url, session_factory=self.session_factory).__enter__()

    def evaluate(self, expression: str, *, await_promise: bool = False) -> Any:
        if self._session is None:
            self._session = self._session_for(self.page.ws_url)
        try:
            return self._session.evaluate(expression, await_promise=await_promise)
        except VSCodeError:
            raise

    def layout(self) -> dict[str, Any]:
        """Editor groups, tabs and visible webviews (group = lane, left to right)."""
        payload = self.evaluate(LAYOUT_JS)
        if not isinstance(payload, dict):
            raise VSCodeError("VERIFICATION_FAILED", "workbench layout probe returned nothing")
        if not payload.get("workbench"):
            raise VSCodeError("CDP_NOT_VERIFIED", "the attached window has no workbench DOM")
        groups = [
            {"index": int(g.get("i", -1)), "x": int(g.get("x", 0)), "width": int(g.get("width", 0))}
            for g in payload.get("groups") or []
            if isinstance(g, dict)
        ]
        tabs = [
            {
                "title": str(t.get("title") or "").strip(),
                "group": int(t.get("group", -1)),
                "active": bool(t.get("active")),
            }
            for t in payload.get("tabs") or []
            if isinstance(t, dict) and str(t.get("title") or "").strip()
        ]
        frames = [
            {
                "group": int(f.get("group", -1)),
                "visible": bool(f.get("visible")),
                "url_id": str(f.get("url_id") or ""),
            }
            for f in payload.get("frames") or []
            if isinstance(f, dict) and str(f.get("url_id") or "")
        ]
        return {
            "product": self.product,
            "port": self.port,
            "pid": self.pid,
            "window_title": str(payload.get("title") or ""),
            "groups": groups,
            "tabs": tabs,
            "frames": frames,
        }

    def activate_tab(self, title: str, group: int) -> dict[str, Any]:
        """Activate one editor tab by title inside a group, then verify it is on top.

        Uses a real CDP mouse move/click at the tab's viewport coordinates (VS Code's own
        event handlers), not a synthetic DOM click. Never opens or closes a tab.
        """
        rect = self.evaluate(
            f"""(() => {{
              const groups = [...document.querySelectorAll('.editor-group-container')];
              const g = groups[{int(group)}];
              if (!g) return null;
              const norm = (s) => s.replace(/\\s+/g, ' ').replace(/[\\u2026]$/, '').trim();
              const want = norm({json.dumps(title)});
              const tabs = [...g.querySelectorAll('.tab')].filter((t) => t.getBoundingClientRect().width > 0);
              const label = (t) => norm((t.querySelector('.label-name') || {{}}).textContent || '');
              // Store titles are full session names; tab labels are CSS-truncated. Match a
              // normalized prefix either way (and strip the ellipsis), exact first.
              const exact = tabs.filter((t) => label(t) === want);
              const prefix = tabs.filter((t) => label(t).startsWith(want) || want.startsWith(label(t)));
              const matched = exact.length ? exact : prefix;
              if (matched.length > 1) return {{ found: false, ambiguous: matched.map(label) }};
              const tab = matched[0];
              if (!tab) return {{ found: false, available: tabs.map(label) }};
              // The tab strip scrolls horizontally; bring the tab on screen before a real
              // mouse click so the coordinates land on the tab, not on a neighbour.
              tab.scrollIntoView({{ block: 'nearest', inline: 'center' }});
              const r = tab.getBoundingClientRect();
              return {{ found: true, x: r.x + r.width / 2, y: r.y + r.height / 2 }};
            }})()"""
        )
        if not isinstance(rect, dict) or not rect.get("found"):
            if isinstance(rect, dict) and rect.get("ambiguous"):
                raise VSCodeError(
                    "AMBIGUOUS_TARGET",
                    f"tab {title!r} matches more than one tab in editor group {group}",
                    {"ambiguous": rect.get("ambiguous") or []},
                )
            available = (rect or {}).get("available") if isinstance(rect, dict) else None
            raise VSCodeError(
                "TARGET_NOT_FOUND",
                f"tab {title!r} not found in editor group {group}",
                {"available": available or []},
            )
        if self._session is None:
            self._session = self._session_for(self.page.ws_url)
        x, y = float(rect["x"]), float(rect["y"])
        self._session.call(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": x, "y": y, "button": "none", "clickCount": 0},
        )
        for event_type in ("mousePressed", "mouseReleased"):
            self._session.call(
                "Input.dispatchMouseEvent",
                {"type": event_type, "x": x, "y": y, "button": "left", "clickCount": 1},
            )
        # Postcondition: the requested tab is actually the group's active tab. A click that
        # missed (scrolled strip, overlay) must not silently type into a neighbour.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            layout = self.layout()
            active = next(
                (
                    tab["title"]
                    for tab in layout["tabs"]
                    if int(tab["group"]) == group and tab["active"]
                ),
                "",
            )
            if _title_matches(title, [active]):
                return {"activated": active, "group": group}
            time.sleep(0.2)
        raise VSCodeError(
            "VERIFICATION_FAILED",
            f"tab {title!r} was clicked but editor group {group} did not switch to it",
        )

    def visible_webview(self, group: int, *, timeout: float = WEBVIEW_LOAD_TIMEOUT_S) -> IDETarget:
        """The webview target actually on top in *group* (VS Code stacks them in an overlay).

        Several webview iframes can report the same group rectangle; the last mounted one is
        the front editor. Its inner title must match the group's active tab — an unmatched
        webview is never returned (typing into a hidden session is how instructions vanish).
        """
        deadline = time.monotonic() + timeout
        while True:
            layout = self.layout()
            active_title = next(
                (
                    tab["title"]
                    for tab in layout["tabs"]
                    if int(tab["group"]) == group and tab["active"]
                ),
                "",
            )
            candidates = [
                frame for frame in layout["frames"] if frame["group"] == group and frame["visible"]
            ]
            fallback: IDETarget | None = None
            for frame in reversed(candidates):
                target = self._target_by_url_id(frame["url_id"])
                if target is None:
                    continue
                fallback = fallback or target
                try:
                    view = ClaudeView(target, session_factory=self.session_factory)
                    try:
                        lines = view.title_lines()
                    finally:
                        view.disconnect()
                except VSCodeError:
                    continue
                if _title_matches(active_title, lines):
                    return target
            if time.monotonic() >= deadline:
                raise VSCodeError(
                    "WEBVIEW_NOT_FRONT",
                    f"editor group {group} has no webview matching its active tab after "
                    f"{timeout:.0f}s (refusing to drive a hidden/stale webview)",
                    {"group": group, "active_title": active_title},
                )
            time.sleep(0.4)

    def _target_by_url_id(self, url_id: str) -> IDETarget | None:
        for row in http_json(self.port, "/json/list"):
            if not isinstance(row, dict):
                continue
            if url_id and url_id in str(row.get("url") or ""):
                ws_url = str(row.get("webSocketDebuggerUrl") or "")
                if ws_url:
                    return IDETarget(
                        id=str(row.get("id") or ""),
                        title=str(row.get("title") or ""),
                        url=str(row.get("url") or ""),
                        ws_url=ws_url,
                        type=str(row.get("type") or ""),
                    )
        return None

    def webview_target(self, url_id: str) -> IDETarget | None:
        """Public lookup for a webview target by the ``?id=`` in its iframe URL."""
        return self._target_by_url_id(url_id)

    def claude_view(self, target: IDETarget) -> "ClaudeView":
        return ClaudeView(target, session_factory=self.session_factory)

    def sidebar(self) -> "ClaudeSidebar":
        """The Claude Code sidebar's session list (ids, full titles, live statuses)."""
        return ClaudeSidebar(self)

    def screenshot(self, out: Path) -> Path:
        """PNG of the editor window (page only — never the desktop)."""
        if self._session is None:
            self._session = self._session_for(self.page.ws_url)
        import base64

        result = self._session.call("Page.captureScreenshot", {"format": "png"})
        data = result.get("data")
        if not data:
            raise VSCodeError("VERIFICATION_FAILED", "CDP returned no screenshot data")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(base64.b64decode(data))
        return out

    def move_tab(
        self, title: str, from_group: int, to_group: int, *, timeout: float = 8.0
    ) -> dict[str, Any]:
        """Move one editor tab to another column, verified. The operator's layout is moved.

        Measured on VS Code 1.142.0: the default keybinding ``Ctrl+Alt+Right`` / ``Left``
        ("View: Move Editor into Next/Previous Group") moves the active editor in ~0.5 s per
        column; the command palette fallback is ~2 s. Both are real workbench commands — no
        drag simulation, no extension API. Postcondition: the tab is in the target group,
        re-read from the live DOM; a move that cannot be observed is a failure.
        """
        from_group = int(from_group)
        to_group = int(to_group)
        if from_group == to_group:
            return {
                "moved": True,
                "method": "noop",
                "from_group": from_group,
                "to_group": to_group,
                "seconds": 0.0,
            }
        self.activate_tab(title, from_group)
        steps = abs(to_group - from_group)
        started = time.monotonic()
        for _ in range(steps):
            current = self._tab_group(title)
            if current == to_group:
                break
            direction = "ArrowRight" if to_group > current else "ArrowLeft"
            key_code = 39 if to_group > current else 37
            if not self._press_column_move(title, direction, key_code):
                break
            if time.monotonic() - started > timeout:
                break
        if self._tab_group(title) == to_group:
            return {
                "moved": True,
                "method": "keybinding",
                "from_group": from_group,
                "to_group": to_group,
                "steps": steps,
                "seconds": round(time.monotonic() - started, 2),
            }
        # No palette/text fallback: typing a command name can land in a session composer and
        # the AI executes it as a task (observed live). Tabs move only through the verified
        # keybinding; anything else is a reported failure for the operator to look at.
        raise VSCodeError(
            "MOVE_FAILED",
            f"tab {title!r} did not reach editor group {to_group} "
            f"(now in {self._tab_group(title)}); keybinding unavailable — no text fallback",
        )

    def _tab_group(self, title: str) -> int:
        matches = _match_tab_groups(self.layout()["tabs"], title)
        return matches[0] if len(matches) == 1 else -1

    def _press_column_move(self, title: str, direction: str, key_code: int) -> bool:
        before = self._tab_group(title)
        if before < 0:
            return False
        expected = before + (1 if key_code == 39 else -1)
        if self._session is None:
            self._session = self._session_for(self.page.ws_url)
        for event_type in ("keyDown", "keyUp"):
            self._session.call(
                "Input.dispatchKeyEvent",
                {
                    "type": event_type,
                    "modifiers": 3,  # Ctrl (2) + Alt (1)
                    "key": direction,
                    "code": direction,
                    "windowsVirtualKeyCode": key_code,
                    "nativeVirtualKeyCode": key_code,
                },
            )
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if self._tab_group(title) == expected:
                return True
            time.sleep(0.15)
        return False

    def _quick_input_open(self) -> bool:
        return bool(
            self.evaluate(
                "(() => {const w=document.querySelector('.quick-input-widget');"
                "if (!w || !w.offsetParent) return false;"
                "const r=w.getBoundingClientRect();"
                "return r.width > 200 && r.height > 20;})()"
            )
        )

    def _wait_quick_input_open(self, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._quick_input_open():
                return True
            time.sleep(0.1)
        return False

    def _quick_input_value(self) -> str:
        return str(
            self.evaluate(
                "(() => {const i=document.querySelector('.quick-input-widget input');"
                "return i ? String(i.value || '') : '';})()"
            )
            or ""
        )

    def _key(self, key: str, code: str, vk: int, modifiers: int = 0) -> None:
        if self._session is None:
            self._session = self._session_for(self.page.ws_url)
        for event_type in ("keyDown", "keyUp"):
            self._session.call(
                "Input.dispatchKeyEvent",
                {
                    "type": event_type,
                    "modifiers": modifiers,
                    "key": key,
                    "code": code,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                },
            )

    def _focus_group(self, group: int) -> None:
        """Click the group's editor area so quick-open lands in that column."""
        layout = self.layout()
        target = next((g for g in layout["groups"] if int(g["index"]) == int(group)), None)
        if target is None:
            raise VSCodeError("TARGET_NOT_FOUND", f"editor group {group} does not exist")
        x = float(target["x"]) + float(target["width"]) / 2
        if self._session is None:
            self._session = self._session_for(self.page.ws_url)
        for event_type in ("mouseMoved", "mousePressed", "mouseReleased"):
            self._session.call(
                "Input.dispatchMouseEvent",
                {"type": event_type, "x": x, "y": 240, "button": "left", "clickCount": 1},
            )

    def open_card(self, path: Path, group: int, *, timeout: float = 12.0) -> dict[str, Any]:
        """Open the rendered review card in *group* (PNG opens natively in the editor).

        Quick-open the absolute path (no search ambiguity), then move the tab into the
        target column if it landed elsewhere. Verified: a tab with that file name exists in
        the target group, re-read from the live layout.
        """
        path = Path(path)
        if not path.is_file():
            raise VSCodeError("INVALID_INPUT", f"review card not written: {path}")
        # Refresh: VS Code caches an open image preview, so a re-rendered card must be
        # reopened. The closed tab is NAVIG's own card (not a session tab).
        for tab in self.layout()["tabs"]:
            if (tab["title"] or "").strip().lower() == path.name.lower():
                self.activate_tab(tab["title"], int(tab["group"]))
                self._key("W", "KeyW", 87, modifiers=2)  # Ctrl+W closes the card preview
                time.sleep(0.4)
                break
        self._focus_group(group)
        self._key("P", "KeyP", 80, modifiers=2)  # Ctrl+P quick open
        if not self._wait_quick_input_open():
            self._key("Escape", "Escape", 27)
            raise VSCodeError(
                "PALETTE_NOT_OPEN",
                f"quick open did not open; refusing to type {str(path)!r} into the editor",
            )
        self._key("A", "KeyA", 65, modifiers=2)  # replace any query
        try:
            if self._session is None:
                self._session = self._session_for(self.page.ws_url)
            self._session.call("Input.insertText", {"text": str(path)})
            deadline = time.monotonic() + 3.0
            value = ""
            while time.monotonic() < deadline:
                value = self._quick_input_value()
                if path.name.lower() in value.lower():
                    break
                time.sleep(0.1)
            if path.name.lower() not in value.lower():
                raise VSCodeError(
                    "PALETTE_TYPING_FAILED",
                    f"quick open did not receive {path.name!r} (value={value!r})",
                )
            self._key("Enter", "Enter", 13)
        except VSCodeError:
            self._key("Escape", "Escape", 27)
            raise
        deadline = time.monotonic() + timeout
        landed = -1
        while time.monotonic() < deadline:
            for tab in self.layout()["tabs"]:
                if (tab["title"] or "").strip().lower() == path.name.lower():
                    landed = int(tab["group"])
                    break
            if landed >= 0:
                break
            time.sleep(0.3)
        if landed < 0:
            raise VSCodeError("VERIFICATION_FAILED", f"quick-open did not open {path.name}")
        if landed != int(group):
            self.move_tab(path.name, landed, int(group))
        return {"opened": True, "group": int(group), "path": str(path), "kind": path.suffix}

    def disconnect(self) -> None:
        if self._session is not None:
            self._session.__exit__(None, None, None)
            self._session = None


SIDEBAR_SESSIONS_JS = r"""
(() => {
  const f = document.getElementById('active-frame');
  const doc = f && f.contentDocument;
  if (!doc) return { reachable: false, rows: [] };
  const rows = [...doc.querySelectorAll('.sessionItem_OOQiHg')].map((el) => {
    const m = (el.id || '').match(/sessions-list-row-([0-9a-f-]{36})/i);
    const dot = el.querySelector('[data-status-dot]');
    return {
      session_id: m ? m[1] : '',
      name: ((el.querySelector('.sessionName_OOQiHg') || {}).textContent || '').trim(),
      status: dot ? String(dot.getAttribute('data-status-dot') || '') : '',
      status_title: dot ? String(dot.getAttribute('title') || '') : '',
      time: ((el.querySelector('.sessionTime_OOQiHg') || {}).textContent || '').trim(),
    };
  }).filter((row) => row.session_id && row.name);
  return { reachable: true, rows };
})()
"""

#: Statuses the Claude Code sidebar uses for a session row ("running" = a live turn).
SIDEBAR_RUNNING = "running"
SIDEBAR_NEEDS_INPUT = "needs-input"
SIDEBAR_WAITING = "waiting"


class ClaudeSidebar:
    """The Claude Code sidebar's session list: session id + full title + live status.

    This is the state the operator reads on the left, and it is reachable without activating
    or resuming any tab — one read resolves every editor tab's session id and working state.
    """

    def __init__(self, ide: "IDE"):
        self._ide = ide

    def _target(self) -> IDETarget | None:
        rows = http_json(self._ide.port, "/json/list")
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not isinstance(row, dict) or str(row.get("type") or "") != "iframe":
                continue
            url = str(row.get("url") or "")
            if "purpose=webviewView" not in url or "Anthropic.claude-code" not in url:
                continue
            ws_url = str(row.get("webSocketDebuggerUrl") or "")
            if ws_url:
                return IDETarget(
                    id=str(row.get("id") or ""),
                    title="claude-sidebar",
                    url=url,
                    ws_url=ws_url,
                    type="iframe",
                )
        return None

    def sessions(self) -> list[dict[str, Any]]:
        target = self._target()
        if target is None:
            return []
        view = ClaudeView(target, session_factory=self._ide.session_factory)
        try:
            payload = view._ensure().evaluate(SIDEBAR_SESSIONS_JS)
        except VSCodeError:
            return []
        finally:
            view.disconnect()
        rows = payload.get("rows") if isinstance(payload, dict) else None
        return rows if isinstance(rows, list) else []

    def status_for(self, session_id: str) -> str:
        for row in self.sessions():
            if row.get("session_id") == session_id:
                return str(row.get("status") or "")
        return ""

    def by_title(self, title: str) -> dict[str, Any] | None:
        """Resolve a (possibly truncated) editor-tab title to one sidebar row."""
        matches = match_sidebar_rows(self.sessions(), title)
        return matches[0] if matches else None


def match_sidebar_rows(rows: list[dict[str, Any]], tab_title: str) -> list[dict[str, Any]]:
    """Rows whose full name matches the tab's label (prefix either way); unique wins."""
    want = _normalize_label(tab_title)
    if len(want) < 4:
        return []
    exact: list[dict[str, Any]] = []
    prefix: list[dict[str, Any]] = []
    for row in rows:
        name = _normalize_label(str(row.get("name") or ""))
        if not name:
            continue
        if name == want:
            exact.append(row)
        elif name.startswith(want) or want.startswith(name):
            prefix.append(row)
    if exact:
        return exact
    return prefix if len(prefix) == 1 else []


def _normalize_ws(value: str) -> str:
    """Collapse whitespace: a contenteditable renders each blank line as an extra ``\\n``."""
    return re.sub(r"\s+", " ", value or "").strip()


def _normalize_label(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def _match_tab_groups(tabs: list[dict[str, Any]], title: str) -> list[int]:
    """Groups of the tabs whose label matches *title* (exact first, then unique prefix).

    Returns every match: callers must fail closed when more than one tab matches, because a
    truncated label can collide with another session and driving the wrong webview would type
    an instruction into the wrong conversation.
    """
    want = _normalize_label(title)
    if len(want) < 4:
        return []
    exact: list[int] = []
    prefix: list[int] = []
    for tab in tabs:
        got = _normalize_label(str(tab.get("title") or ""))
        if not got:
            continue
        if got == want:
            exact.append(int(tab["group"]))
        elif got.startswith(want) or want.startswith(got):
            prefix.append(int(tab["group"]))
    unique = list(dict.fromkeys(exact or prefix))
    if exact:
        return unique
    return unique


def _is_status_line(value: str) -> bool:
    normalized = _normalize_label(value)
    return normalized in ("ready for your input", "claude is working", "resuming")


def _title_matches(tab_title: str, lines: list[str] | None) -> bool:
    """Does a webview's own title match the editor tab that should be on top?

    Tab labels are CSS-truncated with ``…``; webview titles are full. A normalized prefix
    match either way is enough, and status lines never count as a title.
    """
    want = _normalize_label(tab_title)
    if len(want) < 4:
        return False
    for line in lines or []:
        if _is_status_line(line):
            continue
        got = _normalize_label(line)
        if len(got) < 4:
            continue
        if got.startswith(want) or want.startswith(got):
            return True
    return False


def _pick_workbench_page(targets: list[Any]) -> IDETarget | None:
    for row in targets:
        if not isinstance(row, dict) or str(row.get("type") or "") != "page":
            continue
        url = str(row.get("url") or "")
        ws_url = str(row.get("webSocketDebuggerUrl") or "")
        if "workbench/workbench.html" not in url or not ws_url:
            continue
        return IDETarget(
            id=str(row.get("id") or ""),
            title=str(row.get("title") or ""),
            url=url,
            ws_url=ws_url,
        )
    return None


QUESTION_JS = r"""
(() => {
  const f = document.getElementById('active-frame');
  const d = f && f.contentDocument;
  if (!d) return { reachable: false };
  const vh = d.defaultView.innerHeight;
  for (const el of [d.scrollingElement, ...d.querySelectorAll('*')]) {
    if (el && el.scrollHeight > el.clientHeight + 20) { try { el.scrollTop = el.scrollHeight; } catch (e) {} }
  }
  const center = (el) => { const r = el.getBoundingClientRect();
    return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) }; };
  const options = [];
  let submit = null;
  let otherInput = null;
  for (const el of d.querySelectorAll('[role="radio"], button, textarea, [contenteditable="true"]')) {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0 || r.top < 0 || r.bottom > vh) continue;
    const txt = ((el.innerText || el.value || el.textContent || '') + '').replace(/\s+/g, ' ').trim();
    const role = el.getAttribute('role');
    if (role === 'radio') options.push({ text: txt, checked: el.getAttribute('aria-checked'), ...center(el) });
    else if (/submit/i.test(txt) && el.tagName === 'BUTTON') submit = { text: txt, ...center(el) };
    else if (el.tagName === 'TEXTAREA' || el.getAttribute('contenteditable') === 'true') otherInput = center(el);
  }
  const tail = (d.body.innerText || '').slice(-2500);
  return { reachable: true, has_question: !!submit && options.length > 0, options, submit, otherInput, tail };
})()
"""


class ClaudeView:
    """The Claude Code chat webview inside one editor group — read state, type, send."""

    def __init__(
        self, target: IDETarget, *, session_factory: Callable[[str], Any] | None = None
    ):
        self.target = target
        self._factory = session_factory
        self._session: CDPSession | None = None

    def _ensure(self) -> CDPSession:
        if self._session is None:
            self._session = CDPSession(
                self.target.ws_url, session_factory=self._factory
            ).__enter__()
        return self._session

    def read(self) -> dict[str, Any]:
        payload = self._ensure().evaluate(READ_COMPOSER_JS)
        return payload if isinstance(payload, dict) else {"reachable": False}

    def wait_ready(self, *, timeout: float = 25.0, poll: float = 0.5) -> bool:
        """Wait for the chat webview to render its composer (a dormant tab resumes first)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.read()
            if state.get("reachable") and state.get("has_composer"):
                return True
            time.sleep(poll)
        return False

    def title_lines(self) -> list[str]:
        payload = self._ensure().evaluate(READ_TITLE_JS)
        if isinstance(payload, dict):
            return [str(line) for line in (payload.get("lines") or [])]
        return []

    def read_session(self, known_ids: list[str]) -> dict[str, Any]:
        expression = f"({READ_SESSION_JS})({json.dumps(list(known_ids))})"
        payload = self._ensure().evaluate(expression)
        return payload if isinstance(payload, dict) else {"reachable": False}

    def transcript_tail(self, chars: int = 6000) -> str:
        expression = f"({TRANSCRIPT_TAIL_JS})({int(max(200, min(chars, 60000)))})"
        payload = self._ensure().evaluate(expression)
        if isinstance(payload, dict):
            return str(payload.get("text") or "")
        return ""

    def read_question(self) -> dict[str, Any]:
        """The open question card (options + submit), or ``{has_question: False}``."""
        payload = self._ensure().evaluate(QUESTION_JS)
        return payload if isinstance(payload, dict) else {"reachable": False}

    def _click(self, x: int, y: int) -> None:
        sess = self._ensure()
        for event_type in ("mouseMoved", "mousePressed", "mouseReleased"):
            sess.call(
                "Input.dispatchMouseEvent",
                {
                    "type": event_type,
                    "x": x,
                    "y": y,
                    "button": "none" if event_type == "mouseMoved" else "left",
                    "clickCount": 0 if event_type == "mouseMoved" else 1,
                },
            )
            time.sleep(0.1)

    def answer_question(self, *, option: str = "", text: str = "") -> dict[str, Any]:
        """Answer the open question card: click the chosen option (and Other text), submit.

        Verified: the chosen option reports ``aria-checked=true`` before submitting, the
        submit control exists, and the question card is gone afterwards. Never types into a
        composer and never sends an unverified answer.
        """
        state = self.read_question()
        if not state.get("has_question"):
            raise VSCodeError(
                "NO_QUESTION",
                "no open question card in this tab",
                {"tail": str(state.get("tail") or "")[-300:]},
            )
        chosen: dict[str, Any] | None = None
        if option:
            want = _normalize_label(option)
            candidates = [
                item
                for item in state.get("options") or []
                if want and want in _normalize_label(str(item.get("text") or ""))
            ]
            if not candidates:
                raise VSCodeError(
                    "OPTION_NOT_FOUND",
                    f"no option matches {option!r}",
                    {"options": [item.get("text") for item in state.get("options") or []]},
                )
            chosen = candidates[0]
            self._click(int(chosen["x"]), int(chosen["y"]))
            time.sleep(0.4)
            state = self.read_question()
            checked = next(
                (item for item in state.get("options") or [] if item.get("text") == chosen["text"]),
                {},
            )
            if str(checked.get("checked") or "") != "true":
                raise VSCodeError(
                    "VERIFICATION_FAILED",
                    f"option {chosen['text']!r} was not selected",
                )
        if text:
            target = state.get("otherInput")
            if target is None:
                raise VSCodeError(
                    "NO_TEXT_INPUT",
                    "the question card has no free-text input for a custom answer",
                )
            self._click(int(target["x"]), int(target["y"]))
            self._type_multiline(text)
            time.sleep(0.3)
        state = self.read_question()
        submit = state.get("submit")
        if not submit:
            raise VSCodeError("VERIFICATION_FAILED", "the question card has no submit control")
        self._click(int(submit["x"]), int(submit["y"]))
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if not self.read_question().get("has_question"):
                return {"answered": True, "option": (chosen or {}).get("text", ""), "text": text}
            time.sleep(0.4)
        raise VSCodeError("VERIFICATION_FAILED", "the question card did not close after submit")

    def _shift_enter(self) -> None:
        sess = self._ensure()
        # Measured in the real composer: Shift+Enter only inserts a newline when the key-down
        # carries text="\r"; without it the app concatenates the next line with no separator.
        sess.call(
            "Input.dispatchKeyEvent",
            {
                "type": "keyDown",
                "modifiers": 8,  # Shift
                "key": "Enter",
                "code": "Enter",
                "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13,
                "text": "\r",
            },
        )
        sess.call(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "modifiers": 8,
                "key": "Enter",
                "code": "Enter",
                "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13,
            },
        )
        time.sleep(0.05)

    def _type_multiline(self, text: str) -> None:
        """Type real lines: one ``insertText`` per line, Shift+Enter between lines."""
        for index, line in enumerate((text or "").split("\n")):
            if index:
                self._shift_enter()
            if line:
                self._ensure().call("Input.insertText", {"text": line})

    def send(self, text: str, *, wait_seconds: float = 20.0) -> dict[str, Any]:
        """Type *text* into the composer and send it — verified, never assumed.

        Postcondition: the composer is empty AND the chat reports it is working (or the
        transcript grew by the outgoing message). A dispatch that cannot observe that is
        ``VERIFICATION_FAILED``, not success.
        """
        if not (text or "").strip():
            raise VSCodeError("INVALID_INPUT", "refusing to send an empty message")
        if not self.wait_ready():
            raise VSCodeError(
                "CDP_NOT_VERIFIED",
                "Claude Code composer never rendered in this tab (dormant session did not resume)",
            )
        before = self.read()
        if not before.get("reachable"):
            raise VSCodeError("CDP_NOT_VERIFIED", "Claude Code webview content is unreachable")
        if before.get("working"):
            raise VSCodeError(
                "APP_UNRESPONSIVE",
                "this session is already working; refusing to queue a second instruction",
            )
        focus = self._ensure().evaluate(FOCUS_COMPOSER_JS)
        if not (isinstance(focus, dict) and focus.get("ok")):
            raise VSCodeError(
                "VERIFICATION_FAILED",
                f"could not focus the composer: {(focus or {}).get('why', 'unknown')}",
            )
        # Real text input through the browser's input pipeline (React state updates).
        # Multiline prompts are typed line by line with Shift+Enter: one monolithic insertText
        # renders every newline as a space, so a detailed contract reaches the session as one
        # unreadable run-on line.
        self._type_multiline(text)
        state = self.read()
        composer_value = str(state.get("value") or "")
        expected_lines = [_normalize_ws(line) for line in text.splitlines() if line.strip()]
        observed_lines = [_normalize_ws(line) for line in composer_value.splitlines() if line.strip()]
        if expected_lines and observed_lines != expected_lines:
            raise VSCodeError(
                "VERIFICATION_FAILED",
                "the composer did not preserve the instruction's lines (no send attempted)",
                {
                    "composer": composer_value[:300],
                    "expected_lines": len(expected_lines),
                    "observed_lines": len(observed_lines),
                },
            )
        if _normalize_ws(composer_value) != _normalize_ws(text):
            raise VSCodeError(
                "VERIFICATION_FAILED",
                "the composer did not accept the text (no send attempted)",
                {
                    "composer": composer_value[:200],
                    "expected_chars": len(_normalize_ws(text)),
                    "observed_chars": len(_normalize_ws(composer_value)),
                },
            )
        if state.get("send_disabled"):
            raise VSCodeError(
                "VERIFICATION_FAILED",
                "the send button stayed disabled after typing (no send attempted)",
            )
        click = self._ensure().evaluate(CLICK_SEND_JS)
        if not (isinstance(click, dict) and click.get("ok")):
            raise VSCodeError(
                "VERIFICATION_FAILED",
                f"send click refused: {(click or {}).get('why', 'unknown')}",
            )
        deadline = time.monotonic() + wait_seconds
        observed: dict[str, Any] = {}
        while time.monotonic() < deadline:
            observed = self.read()
            composer_empty = not str(observed.get("value") or "").strip()
            if composer_empty:
                # The message left the box: a dispatched click is not success, but an
                # emptied composer is the editor's own acknowledgement of the send.
                return {
                    "sent": True,
                    "working": bool(observed.get("working")),
                    "composer_empty": True,
                }
            time.sleep(0.5)
        raise VSCodeError(
            "VERIFICATION_FAILED",
            "message dispatched but the chat never observed it (composer state unchanged)",
            {"observed": {k: observed.get(k) for k in ("value", "working", "send_disabled")}},
        )

    def wait_settled(self, *, timeout: float = 900.0, poll: float = 3.0) -> bool:
        """True when the chat stops reporting work. False on timeout (honest unknown)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.read()
            if not state.get("reachable"):
                return False
            if not state.get("working"):
                return True
            time.sleep(poll)
        return False

    def screenshot(self, out: Path) -> Path:
        import base64

        result = self._ensure().call("Page.captureScreenshot", {"format": "png"})
        data = result.get("data")
        if not data:
            raise VSCodeError("VERIFICATION_FAILED", "CDP returned no screenshot data")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(base64.b64decode(data))
        return out

    def disconnect(self) -> None:
        if self._session is not None:
            self._session.__exit__(None, None, None)
            self._session = None
