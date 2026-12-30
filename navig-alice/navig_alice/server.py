"""The skill's HTTP surface: stdlib ``ThreadingHTTPServer``, no runtime dependency.

Routes
------
``POST /alice``
    The Yandex Dialogs webhook. Yandex does not sign webhook requests, so the locks are:
    **skill-id pinning** (``alice.skill_id`` — a request for any other skill is refused),
    an optional **shared secret** for deployments behind a proxy that can inject
    ``X-Webhook-Token`` (or ``?token=``), and the documented deployment shape — bind
    loopback, expose it through cloudflared. Bodies and headers are never logged.
``GET /health``
    Liveness JSON. Booleans only: it never reveals the skill id or an OAuth token.

Malformed requests are answered with a 4xx and a small JSON error — never a 500 and
never a traceback. A handler crash still produces a *valid Dialogs response*, so Alice
says "something went wrong" instead of the skill timing out.

The response deadline is 4.5 s; dispatch is bounded by ``alice.timeout`` (3.5 s default)
so a slow command is answered honestly rather than leaving Alice waiting.
"""

from __future__ import annotations

import hmac
import json
import logging
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

from navig_alice import __version__, protocol, speech
from navig_alice.config import Settings, is_loopback_host
from navig_alice.handler import AliceHandler
from navig_alice.protocol import ProtocolError

_log = logging.getLogger(__name__)

ALICE_PATH = "/alice"
HEALTH_PATH = "/health"
MAX_BODY_BYTES = 1024 * 1024


@dataclass(frozen=True)
class HttpResult:
    """A route result — status + JSON payload (transport-free, so tests can call it)."""

    status: int
    payload: dict[str, Any]


def _header(headers: Mapping[str, str], name: str) -> str:
    wanted = name.strip().lower()
    for key, value in headers.items():
        if str(key).strip().lower() == wanted:
            return str(value).strip()
    return ""


class AliceApp:
    """Routing + guards, independent of the socket layer."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        handler: AliceHandler | None = None,
    ) -> None:
        self.settings = settings or Settings.load()
        self.handler = handler or AliceHandler(settings=self.settings)
        self.started = time.monotonic()
        self.requests = 0

    # ── routing ─────────────────────────────────────────────────────────────

    def handle(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> HttpResult:
        """Route one request. Pure: no sockets, so it is directly testable."""
        self.requests += 1
        parts = urlsplit(path)
        query = parse_qs(parts.query)
        if parts.path == ALICE_PATH:
            if method != "POST":
                return HttpResult(405, {"ok": False, "error": "method not allowed"})
            return self.alice(headers, query, body)
        if parts.path == HEALTH_PATH:
            if method not in ("GET", "HEAD"):
                return HttpResult(405, {"ok": False, "error": "method not allowed"})
            return HttpResult(200, self.health())
        return HttpResult(404, {"ok": False, "error": "not found"})

    def health(self) -> dict[str, Any]:
        """Liveness payload — booleans only, never the skill id or the token."""
        return {
            "ok": True,
            "service": "navig-alice",
            "version": __version__,
            "skill_id_configured": bool(self.settings.skill_id),
            "webhook_secret_configured": bool(self.settings.webhook_secret),
            "iot_token_configured": self.settings.iot_configured,
            "timeout_s": self.settings.timeout,
            "requests": self.requests,
            "uptime_s": round(time.monotonic() - self.started, 1),
        }

    # ── the webhook ─────────────────────────────────────────────────────────

    def alice(
        self,
        headers: Mapping[str, str],
        query: Mapping[str, list[str]],
        body: bytes,
    ) -> HttpResult:
        """The ``POST /alice`` route: guard, parse, dispatch."""
        if len(body) > MAX_BODY_BYTES:
            return HttpResult(413, {"ok": False, "error": "request body too large"})
        if not body:
            return HttpResult(400, {"ok": False, "error": "empty request body"})
        if not self._secret_ok(headers, query):
            _log.warning("rejected a request with a bad webhook secret")
            return HttpResult(401, {"ok": False, "error": "invalid webhook secret"})
        try:
            raw = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return HttpResult(400, {"ok": False, "error": "request body is not valid JSON"})
        try:
            request = protocol.parse_request(raw)
        except ProtocolError as exc:
            _log.info("rejected a malformed Dialogs request: %s", exc)
            return HttpResult(400, {"ok": False, "error": str(exc)})
        if not self._skill_ok(request.skill_id):
            _log.warning("rejected a request for another skill id")
            return HttpResult(401, {"ok": False, "error": "skill id mismatch"})
        try:
            response = self.handler.handle(request)
        except Exception as exc:  # noqa: BLE001 - the endpoint must answer, not traceback
            _log.error("Dialogs %s request failed (%s)", request.type, type(exc).__name__)
            lang = speech.language_for_locale(request.locale)
            return HttpResult(200, protocol.response(speech.render("apology", lang=lang)))
        intent = ""
        session_state = response.get("session_state")
        if isinstance(session_state, dict):
            intent = str(session_state.get("intent") or "")
        _log.info(
            "Dialogs %s%s handled",
            request.type,
            f" ({intent})" if intent else "",
        )
        return HttpResult(200, response)

    def _secret_ok(self, headers: Mapping[str, str], query: Mapping[str, list[str]]) -> bool:
        expected = self.settings.webhook_secret.strip()
        if not expected:
            return True
        provided = _header(headers, "X-Webhook-Token")
        if not provided:
            values = query.get("token")
            provided = values[0].strip() if values else ""
        return bool(provided) and hmac.compare_digest(provided, expected)

    def _skill_ok(self, skill_id: str) -> bool:
        expected = self.settings.skill_id.strip()
        if not expected:
            return True
        # Yandex always includes session.skill_id; an empty one is a hand-made request and
        # is allowed so `navig alice test`-style clients and probes keep working locally.
        if not skill_id:
            return True
        return hmac.compare_digest(skill_id, expected)


class _AliceHandler(BaseHTTPRequestHandler):
    """Thin HTTP adapter over :class:`AliceApp`."""

    server_version = "navig-alice"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    app: AliceApp

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler naming
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        body = b""
        if method == "POST":
            length_header = self.headers.get("Content-Length")
            try:
                length = int(length_header or "")
            except (TypeError, ValueError):
                self._send(411, {"ok": False, "error": "Content-Length required"}, head=False)
                return
            if length < 0 or length > MAX_BODY_BYTES:
                self._send(413, {"ok": False, "error": "request body too large"}, head=False)
                return
            body = self.rfile.read(length)
        result = self.app.handle(method, self.path, self.headers, body)
        self._send(result.status, result.payload, head=(method == "HEAD"))

    def _send(self, status: int, payload: dict[str, Any], *, head: bool) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):  # pragma: no cover - client vanished
                _log.debug("client disconnected before the response was written")

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        _log.info(
            "%s %s %s -> %s",
            self.client_address[0] if self.client_address else "?",
            getattr(self, "command", "?"),
            urlsplit(getattr(self, "path", "")).path,
            code,
        )

    def log_error(self, format: str, *args: Any) -> None:  # noqa: A002 - base signature
        _log.warning(
            "HTTP error from %s: %s",
            getattr(self, "client_address", ("?",))[0],
            format % args,
        )


class ThreadingAliceServer(ThreadingHTTPServer):
    """A threaded server with clean reuse and daemon request threads."""

    daemon_threads = True
    allow_reuse_address = True


def make_server(host: str, port: int, app: AliceApp) -> ThreadingAliceServer:
    """Build (but do not start) the HTTP server for *app*."""
    handler_class = type("BoundAliceHandler", (_AliceHandler,), {"app": app})
    return ThreadingAliceServer((host, port), handler_class)


def serve(
    host: str,
    port: int,
    app: AliceApp,
    *,
    log_level: int | None = None,
) -> int:
    """Run until Ctrl+C; returns the process exit status."""
    if log_level is not None:
        _log.setLevel(log_level)
    server = make_server(host, port, app)
    bound_host, bound_port = server.server_address[:2]
    _log.info(
        "navig-alice listening on http://%s:%s%s (health: http://%s:%s%s)",
        bound_host,
        bound_port,
        ALICE_PATH,
        bound_host,
        bound_port,
        HEALTH_PATH,
    )
    if not is_loopback_host(str(bound_host)):
        _log.warning(
            "bound to %s — Yandex Dialogs has no request signature, so keep skill-id "
            "pinning on and put this behind the documented cloudflared tunnel",
            bound_host,
        )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        _log.info("stopping navig-alice (Ctrl+C)")
    finally:
        server.server_close()
    _log.info("navig-alice stopped")
    return 0
