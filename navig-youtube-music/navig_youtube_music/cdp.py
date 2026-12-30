"""A minimal Chrome DevTools Protocol client for the app's *existing* debug port.

Why this exists instead of reusing ``navig_browser``'s Playwright session: the installed app
runs Chromium 150 and was not started with ``--remote-allow-origins``, so a CDP WebSocket
handshake that carries an ``Origin`` header is rejected with HTTP 403 (measured: Playwright
1.60's ``connect_over_cdp`` hangs/times out against it; a handshake without ``Origin``
succeeds). The app is the operator's session and must not be relaunched or have its security
posture widened to suit a client, so the plugin speaks the protocol directly — no Origin, no
launch, no close, no proxy.

NAVIG's CDP *verification* surface is reused where it exists:
``navig_browser.targets.list_debug_browsers()`` attributes a port to its owning process when
the package is installed. Everything else here is YTM-specific and small.

Hard rules (all enforced in code, pinned by tests):

* loopback only — refused before a socket is opened;
* never call ``Browser.close`` / ``Page.close``: disconnecting closes the WebSocket only and
  the operator's app keeps running (same rule as ``navig-perplexity``);
* identify the app by User-Agent + a live page predicate, never by port number;
* nothing in this module writes to the app's profile or session.
"""

from __future__ import annotations

import base64
import json
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from . import app as appmod
from .errors import (
    CDP_NOT_VERIFIED,
    CDP_PAGE_NOT_FOUND,
    CDP_PROTOCOL_ERROR,
    CDP_UNAVAILABLE,
    INVALID_INPUT,
    MusicError,
    TIMEOUT,
)

#: Auxiliary Electron windows the app opens; never a music page.
AUX_PAGE_MARKERS = (
    "api-integrations",
    "youtube/toolbar",
    "youtube/loading",
    "toolbar",
    "miniplayer",
    "trayview",
)

#: The page the plugin drives: the embedded YouTube Music site view.
MUSIC_URL_PREFIX = "https://music.youtube.com"

#: A page is only driven once the music app itself rendered (not just the shell).
MUSIC_READY_JS = (
    "(() => !!(document.querySelector('ytmusic-app, ytmusic-nav-bar, ytmusic-player-bar')))()"
)


@dataclass(frozen=True)
class CDPTarget:
    id: str
    type: str
    title: str
    url: str
    ws_url: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "title": self.title,
            "url": self.url,
            "web_socket": bool(self.ws_url),
        }


def list_targets(port: int, timeout: float = 2.0) -> list[CDPTarget]:
    """Read ``/json/list`` (loopback, no Origin) without attaching to anything."""
    if not appmod.is_loopback_url(f"http://127.0.0.1:{port}/"):
        raise MusicError(CDP_UNAVAILABLE, f"refusing a non-loopback CDP port: {port}")
    # ``/json/list`` returns a JSON LIST, so it cannot go through ``app.http_json``.
    raw = _http_list(port, timeout=timeout)
    if raw is None:
        report = _diagnose_unreachable(port)
        raise MusicError(
            CDP_UNAVAILABLE,
            f"no CDP target answers on 127.0.0.1:{port}",
            report,
            {"port": port},
        )
    targets: list[CDPTarget] = []
    for index, row in enumerate(raw or []):
        targets.append(
            CDPTarget(
                id=str(row.get("id") or index),
                type=str(row.get("type") or ""),
                title=str(row.get("title") or ""),
                url=str(row.get("url") or ""),
                ws_url=str(row.get("webSocketDebuggerUrl") or ""),
            )
        )
    return targets


def _http_list(port: int, timeout: float = 2.0) -> list[dict[str, Any]] | None:
    import urllib.error  # noqa: PLC0415 - local, keeps module import cheap
    import urllib.request

    try:
        with appmod.open_loopback(f"http://127.0.0.1:{port}/json/list", timeout=timeout) as response:
            raw = response.read()
    except (urllib.error.URLError, OSError, ValueError):
        return None
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return data if isinstance(data, list) else None


def _diagnose_unreachable(port: int) -> str:
    """Distinguish "nothing listening" from "the app is wedged but holds the socket"."""
    if not appmod.tcp_accepts(port):
        return (
            "Nothing listens on that port. The app exposes CDP only when it was started with "
            "--remote-debugging-port. NAVIG never relaunches the operator's app; quit and "
            "reopen it the usual way, or run `navig music doctor` for the exact state."
        )
    return (
        "The port accepts TCP but never answers /json/version — the app is running but its "
        "main process is wedged (a known failure mode when its stdout pipe dies). NAVIG never "
        "kills the operator's session: quit and reopen the app, then retry."
    )


# ── target selection (pure, so it is testable without the app) ───────────────


def is_aux_page(url: str) -> bool:
    lowered = (url or "").lower()
    return any(marker in lowered for marker in AUX_PAGE_MARKERS)


def page_rank(url: str, title: str) -> tuple[int, int]:
    """Rank candidate pages best-first. Pure: mirror of perplexity's ``page_rank`` idea."""
    url_l = (url or "").lower()
    title_l = (title or "").lower()
    if url_l.startswith(MUSIC_URL_PREFIX):
        path_rank = 0
        if "/watch" in url_l:
            path_rank = 0
        elif "/search" in url_l or "/playlist" in url_l or "/browse" in url_l:
            path_rank = 1
        elif url_l.rstrip("/") == MUSIC_URL_PREFIX:
            path_rank = 2
        return (0, path_rank)
    if "music.youtube.com" in url_l:
        return (1, 0)
    if "youtube music" in title_l and not is_aux_page(url_l):
        return (2, 0)
    return (3, 0)


def rank_targets(targets: Iterable[CDPTarget]) -> list[CDPTarget]:
    """Only ``page`` targets, auxiliary app windows last/removed, music pages first."""
    pages = [t for t in targets if t.type == "page" and t.ws_url]
    usable = [t for t in pages if t.url and not t.url.startswith("about:blank")]
    return sorted(usable, key=lambda t: page_rank(t.url, t.title))


def best_target(targets: Iterable[CDPTarget]) -> CDPTarget | None:
    ranked = rank_targets(targets)
    return ranked[0] if ranked else None


# ── the session ─────────────────────────────────────────────────────────────


class CDPSession:
    """One WebSocket session to a page target. Closing it never closes the app."""

    transport = "cdp"

    def __init__(
        self,
        port: int,
        *,
        target: CDPTarget | None = None,
        timeout: float = 10.0,
        max_message_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        self.port = int(port)
        self.timeout = float(timeout)
        self._target = target
        self._ws = None
        self._id = 0
        self._max_message_bytes = max_message_bytes
        #: Unsolicited protocol events seen while waiting for a command reply. Kept so a
        #: caller can wait for one *after* it sent the click that produces it (the file
        #: chooser is opened by a page action, then announced as an event).
        self._events: deque[dict[str, Any]] = deque(maxlen=200)

    # lifecycle ---------------------------------------------------------------

    def __enter__(self) -> CDPSession:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def target(self) -> CDPTarget:
        if self._target is None:
            self._target = self._resolve_target()
        return self._target

    def _resolve_target(self) -> CDPTarget:
        targets = list_targets(self.port, timeout=min(self.timeout, 3.0))
        chosen = best_target(targets)
        if chosen is None:
            raise MusicError(
                CDP_PAGE_NOT_FOUND,
                "the app has no YouTube Music page to drive",
                "Open the main window and let YouTube Music load, then retry.",
                {"port": self.port, "pages": [t.as_dict() for t in targets]},
            )
        return chosen

    def start(self) -> CDPSession:
        if not appmod.cdp_is_app(self.port):
            raise MusicError(
                CDP_NOT_VERIFIED,
                f"CDP on 127.0.0.1:{self.port} is not the YouTube Music desktop app",
                "The endpoint's User-Agent must name YouTubeMusicforDesktop. "
                f"Port owner: {appmod.port_owner_hint(self.port) or 'unknown'}.",
                {"port": self.port},
            )
        try:
            from websockets.sync.client import connect  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover - declared dependency
            raise MusicError(
                CDP_UNAVAILABLE, "the websockets package is required for the CDP transport"
            ) from exc
        target = self.target
        if not appmod.is_loopback_url(target.ws_url):
            raise MusicError(CDP_UNAVAILABLE, f"refusing a non-loopback CDP URL: {target.ws_url}")
        try:
            # No ``origin`` argument: the app rejects an Origin-carrying handshake (403).
            self._ws = connect(
                target.ws_url,
                open_timeout=self.timeout,
                close_timeout=2,
                max_size=self._max_message_bytes,
                # A system HTTP proxy would otherwise capture the CDP WebSocket.
                proxy=None,
            )
        except Exception as exc:  # noqa: BLE001 - every failure is "cannot attach"
            raise MusicError(
                CDP_UNAVAILABLE,
                f"could not open a CDP session to {target.title or target.url}: {exc}",
                "The app may be busy. `navig music status` shows whether CDP still answers.",
                {"port": self.port},
            ) from exc
        try:
            self.call("Runtime.enable")
        except MusicError:
            self.close()
            raise
        return self

    def close(self) -> None:
        """Disconnect only. The operator's app keeps running — by design, and by rule."""
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001 - a dying socket is not a failure
                pass

    # protocol ----------------------------------------------------------------

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        ws = self._ws
        if ws is None:
            raise MusicError(CDP_UNAVAILABLE, "the CDP session is not open")
        self._id += 1
        message_id = self._id
        try:
            ws.send(json.dumps({"id": message_id, "method": method, "params": params or {}}))
        except Exception as exc:  # noqa: BLE001
            raise MusicError(CDP_UNAVAILABLE, f"CDP send failed: {exc}") from exc
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            try:
                remaining = max(0.05, deadline - time.monotonic())
                raw = ws.recv(timeout=remaining)
            except TimeoutError:
                break
            except Exception as exc:  # noqa: BLE001 - the app closed the socket
                raise MusicError(
                    CDP_UNAVAILABLE,
                    f"the CDP connection was lost: {exc}",
                    "The app may have been closed or restarted. Run `navig music status`.",
                ) from exc
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if message.get("id") != message_id:
                if "method" in message:
                    self._events.append(message)
                continue  # an unsolicited event (e.g. Runtime.consoleAPICalled)
            if "error" in message:
                raise MusicError(
                    CDP_PROTOCOL_ERROR,
                    f"CDP {method} failed: {message['error'].get('message', message['error'])}",
                    details={"method": method, "error": message["error"]},
                )
            return message.get("result") or {}
        raise MusicError(
            TIMEOUT,
            f"CDP {method} did not answer within {self.timeout:.0f}s",
            "The app's renderer may be busy loading.",
            {"port": self.port, "method": method},
        )

    def evaluate(self, expression: str, *, await_promise: bool = True) -> Any:
        """Run JS in the music page and return its value. Raises on a page exception."""
        if not (expression or "").strip():
            raise MusicError(INVALID_INPUT, "empty CDP expression")
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": bool(await_promise),
                "userGesture": False,
            },
        )
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            description = (
                (details.get("exception") or {}).get("description")
                or details.get("text")
                or "page exception"
            )
            raise MusicError(
                CDP_PROTOCOL_ERROR, f"the page raised: {str(description)[:300]}"
            )
        return (result.get("result") or {}).get("value")

    # page input (real events; the app's menus ignore synthetic element.click()) ----------

    def wait_event(self, method: str, *, timeout: float = 10.0) -> dict[str, Any] | None:
        """Wait for one protocol event (e.g. ``Page.fileChooserOpened``).

        Events that arrived while other commands were running are drained first; unrelated
        events are kept for a later call. Returns ``None`` on timeout — callers decide whether
        that is a failure (never a silent success).
        """
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            while self._events:
                event = self._events.popleft()
                if event.get("method") == method:
                    return event
            ws = self._ws
            if ws is None:
                raise MusicError(CDP_UNAVAILABLE, "the CDP session is not open")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                raw = ws.recv(timeout=remaining)
            except TimeoutError:
                return None
            except Exception as exc:  # noqa: BLE001 - the app closed the socket
                raise MusicError(
                    CDP_UNAVAILABLE, f"the CDP connection was lost: {exc}"
                ) from exc
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if message.get("method") == method:
                return message
            if "method" in message:
                self._events.append(message)

    def mouse_click(self, x: float, y: float) -> None:
        """A real left click at page coordinates (press + release)."""
        for phase in ("mousePressed", "mouseReleased"):
            self.call(
                "Input.dispatchMouseEvent",
                {
                    "type": phase,
                    "x": float(x),
                    "y": float(y),
                    "button": "left",
                    "clickCount": 1,
                },
            )

    def click_element(self, expression: str, *, selector: str = "") -> dict[str, Any]:
        """Evaluate *expression* to an element's centre rect, then click it for real.

        The expression must return ``{x, y}`` or ``null``. Synthetic ``element.click()`` does
        not open the app's Polymer menus reliably (measured), so this exists.
        """
        rect = self.evaluate(expression)
        if not isinstance(rect, dict) or "x" not in rect or "y" not in rect:
            raise MusicError(
                CDP_PROTOCOL_ERROR,
                f"could not locate the element to click{f' ({selector})' if selector else ''}",
            )
        self.mouse_click(float(rect["x"]), float(rect["y"]))
        return rect

    def set_file_input_files(self, files: list[str], *, backend_node_id: int) -> dict[str, Any]:
        """Fill a file-chooser input by node id (never touches the OS file dialog)."""
        if not files:
            raise MusicError(INVALID_INPUT, "no files to set on the page")
        self.call(
            "DOM.setFileInputFiles",
            {"files": [str(Path(item).expanduser().resolve()) for item in files],
             "backendNodeId": int(backend_node_id)},
        )
        return {"ok": True, "files": list(files), "backend_node_id": int(backend_node_id)}

    def verify_page(self, *, timeout: float = 8.0) -> dict[str, Any]:
        """Prove the chosen page is the real music app, not the Electron shell."""
        if appmod.wait_until(
            lambda: bool(self.evaluate(MUSIC_READY_JS)), timeout=timeout, interval=0.3
        ):
            return {
                "port": self.port,
                "target_id": self.target.id,
                "url": self.target.url,
                "ready": True,
                "ua_marker": appmod.UA_MARKER,
            }
        evaluated = self.evaluate("({url: location.href, title: document.title})")
        raise MusicError(
            CDP_NOT_VERIFIED,
            "the CDP page does not look like the YouTube Music app",
            "Open the app's main window (not a settings/mini window) and retry.",
            {"port": self.port, "page": evaluated},
        )

    def dispatch_navigation(self, endpoint: dict[str, Any]) -> dict[str, Any]:
        """Use the app's own in-page router (the same ``yt-navigate`` event its API uses)."""
        payload = json.dumps(endpoint)
        expression = (
            "(() => {"
            f"const endpoint = {payload};"
            "document.dispatchEvent(new CustomEvent('yt-navigate', {detail: {endpoint}}));"
            "return {ok: true};"
            "})()"
        )
        self.evaluate(expression)
        return {"ok": True, "endpoint": endpoint}

    def wait_for_js(self, expression: str, *, timeout: float = 12.0, interval: float = 0.35) -> Any:
        """Poll a JS predicate until truthy; raise a typed timeout with the page's URL."""
        deadline = time.monotonic() + max(0.0, timeout)
        last: Any = None
        while time.monotonic() < deadline:
            try:
                last = self.evaluate(expression)
            except MusicError as exc:
                if exc.code != CDP_PROTOCOL_ERROR:
                    raise
                last = None
            if last:
                return last
            time.sleep(interval)
        location = self.evaluate("location.href")
        raise MusicError(
            TIMEOUT,
            f"the app's page did not reach the expected state within {timeout:.0f}s",
            "YouTube Music may be slow or offline. Retry, or inspect `navig music screenshot`.",
            {"expression": expression[:200], "url": location, "last": last},
        )

    # screenshots -------------------------------------------------------------

    def screenshot(self, path: str | Path, *, full_page: bool = False) -> dict[str, Any]:
        """Capture the music page only (never the desktop) as a PNG on disk."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        params: dict[str, Any] = {"format": "png", "fromSurface": True}
        if full_page:
            params["captureBeyondViewport"] = True
        result = self.call("Page.captureScreenshot", params)
        raw = result.get("data") or ""
        if not raw:
            raise MusicError(CDP_PROTOCOL_ERROR, "the app returned an empty screenshot")
        try:
            data = base64.b64decode(raw)
        except ValueError as exc:
            raise MusicError(CDP_PROTOCOL_ERROR, f"invalid screenshot payload: {exc}") from exc
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise MusicError(
                CDP_PROTOCOL_ERROR, "the screenshot payload is not a PNG"
            )
        target.write_bytes(data)
        return {
            "ok": target.exists(),
            "path": str(target),
            "bytes": target.stat().st_size,
            "transport": "cdp",
            "via": "cdp-page-screenshot",
            "fallback": False,
            "note": "captured the YouTube Music page in the app window, not the desktop",
        }


# ── combined verification for status/doctor ─────────────────────────────────


def approve_pending(
    port: int,
    code: str,
    *,
    timeout: float = 35.0,
    poll_s: float = 0.5,
) -> dict[str, Any]:
    """Click the app's own **Allow** for a pending pairing whose code matches.

    Only called when the caller explicitly passed ``--approve``: the operator asked for the
    pairing on the command line, and the app still records the client and shows it in
    Settings. The match is by the displayed code, so a stale/other pending request is never
    approved by accident.
    """
    wanted = (code or "").strip().upper()
    if not wanted:
        raise MusicError(INVALID_INPUT, "no pairing code to approve")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        targets = list_targets(port, timeout=2.0)
        settings_target = next(
            (
                target
                for target in targets
                if target.type == "page" and "api-integrations/authentication" in target.url
            ),
            None,
        )
        if settings_target is not None:
            session = CDPSession(port, target=settings_target, timeout=4.0)
            try:
                session.start()
            except MusicError:
                session.close()
                time.sleep(poll_s)
                continue
            try:
                result = session.evaluate(
                    "(() => {"
                    f"const code = {wanted!r};"
                    "const buttons = Array.from(document.querySelectorAll('button'));"
                    "const allow = buttons.find((b) => (b.textContent || '').trim() === 'Allow');"
                    "if (!allow) return {ok: false, reason: 'no allow button'};"
                    "const page = document.body ? (document.body.innerText || '') : '';"
                    "if (page.indexOf(code) === -1) return {ok: false, reason: 'code not shown'};"
                    "allow.click();"
                    "return {ok: true};"
                    "})()"
                )
            finally:
                session.close()
            if isinstance(result, dict) and result.get("ok"):
                return {"ok": True, "approved": True, "code": wanted}
        time.sleep(poll_s)
    return {"ok": False, "approved": False, "reason": "the app showed no matching Allow request"}


def verify(port: int) -> dict[str, Any]:
    """Prove CDP identity *and* page readiness; returns evidence, raises on failure."""
    version = appmod.cdp_version(port)
    if not version:
        raise MusicError(CDP_UNAVAILABLE, f"no CDP answer on 127.0.0.1:{port}", _diagnose_unreachable(port))
    ua = str(version.get("User-Agent", ""))
    if appmod.UA_MARKER.lower() not in ua.lower():
        raise MusicError(
            CDP_NOT_VERIFIED,
            "the CDP endpoint does not belong to the YouTube Music desktop app",
            f"User-Agent: {ua[:160] or '(empty)'}",
            {"port": port},
        )
    with CDPSession(port, timeout=12.0) as session:
        page = session.verify_page()
    return {
        "port": port,
        "user_agent": ua,
        "browser": version.get("Browser", ""),
        "page": page,
        "verified": True,
    }
