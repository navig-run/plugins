"""The skill's HTTP surface: stdlib ``ThreadingHTTPServer``, no runtime dependency.

Routes
------
``POST /alexa``
    The Alexa Custom Skill endpoint. With verification enabled (the default) every
    request is checked by :mod:`navig_alexa.verify` before the body is parsed.
``GET /health``
    Liveness JSON for a tunnel/uptime check. No secrets: a boolean says whether a
    skill id is configured, never the id itself.

Logging is request-level only — type, intent, status, client IP. Headers and
bodies are never logged, so a stray token in a body cannot leak into a log file.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import urlsplit

from navig_alexa import __version__, responses
from navig_alexa.config import Settings, is_loopback_host
from navig_alexa.handler import SkillHandler
from navig_alexa.verify import RequestVerifier, VerificationError

_log = logging.getLogger(__name__)

ALEXA_PATH = "/alexa"
HEALTH_PATH = "/health"
MAX_BODY_BYTES = 1024 * 1024
APOLOGY = "Sorry, something went wrong on the NAVIG side. Try again in a moment."


@dataclass(frozen=True)
class HttpResult:
    """A route result — status + JSON payload (kept transport-free so tests can call it)."""

    status: int
    payload: dict[str, Any]


class SkillApp:
    """Routing + request verification, independent of the socket layer."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        handler: SkillHandler | None = None,
        verifier: RequestVerifier | None = None,
        verification: bool = True,
    ) -> None:
        self.settings = settings or Settings.load()
        self.handler = handler or SkillHandler(settings=self.settings)
        if verifier is not None:
            self.verifier: RequestVerifier | None = verifier
        elif verification:
            self.verifier = RequestVerifier(expected_skill_id=self.settings.skill_id)
        else:
            self.verifier = None
        self.started = time.monotonic()
        self.requests = 0

    @property
    def verification_enabled(self) -> bool:
        return self.verifier is not None

    def handle(self, method: str, path: str, headers: Mapping[str, str], body: bytes) -> HttpResult:
        """Route one request. Pure: no sockets, so it is directly testable."""
        self.requests += 1
        route = urlsplit(path).path
        if route == ALEXA_PATH:
            if method != "POST":
                return HttpResult(405, {"ok": False, "error": "method not allowed"})
            return self.alexa(headers, body)
        if route == HEALTH_PATH:
            if method not in ("GET", "HEAD"):
                return HttpResult(405, {"ok": False, "error": "method not allowed"})
            return HttpResult(200, self.health())
        return HttpResult(404, {"ok": False, "error": "not found"})

    def health(self) -> dict[str, Any]:
        """Liveness payload — booleans only, never the skill id or a token."""
        return {
            "ok": True,
            "service": "navig-alexa",
            "version": __version__,
            "verification": self.verification_enabled,
            "skill_id_configured": bool(self.settings.skill_id),
            "requests": self.requests,
            "uptime_s": round(time.monotonic() - self.started, 1),
        }

    def alexa(self, headers: Mapping[str, str], body: bytes) -> HttpResult:
        """The ``POST /alexa`` route: verify, parse, dispatch."""
        if len(body) > MAX_BODY_BYTES:
            return HttpResult(413, {"ok": False, "error": "request body too large"})
        if not body:
            return HttpResult(400, {"ok": False, "error": "empty request body"})
        if self.verifier is not None:
            try:
                self.verifier.verify(headers, body)
            except VerificationError as exc:
                # Log the reason only — never the headers or the body.
                _log.warning("rejected an Alexa request: %s", exc.reason)
                return HttpResult(401, {"ok": False, "error": "request verification failed"})
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return HttpResult(400, {"ok": False, "error": "request body is not valid JSON"})
        if not isinstance(payload, dict):
            return HttpResult(400, {"ok": False, "error": "request body is not a JSON object"})
        request = payload.get("request")
        request_type = request.get("type") if isinstance(request, dict) else None
        intent_name = ""
        if isinstance(request, dict) and isinstance(request.get("intent"), dict):
            value = request["intent"].get("name")
            intent_name = value if isinstance(value, str) else ""
        try:
            response = self.handler.handle(payload)
        except Exception as exc:  # noqa: BLE001 - the endpoint must answer, not traceback
            _log.error(
                "Alexa %s request failed (%s)", request_type or "unknown", type(exc).__name__
            )
            return HttpResult(200, responses.response(APOLOGY))
        _log.info(
            "Alexa %s%s handled",
            request_type or "unknown",
            f" {intent_name}" if intent_name else "",
        )
        return HttpResult(200, response)


class _AlexaHandler(BaseHTTPRequestHandler):
    """Thin HTTP adapter over :class:`SkillApp`."""

    server_version = "navig-alexa"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    app: SkillApp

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
        data = json.dumps(payload).encode("utf-8")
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
        _log.warning("HTTP error from %s: %s", getattr(self, "client_address", ("?",))[0],
                     format % args)


class ThreadingAlexaServer(ThreadingHTTPServer):
    """A threaded server with clean reuse and daemon request threads."""

    daemon_threads = True
    allow_reuse_address = True


def make_server(host: str, port: int, app: SkillApp) -> ThreadingAlexaServer:
    """Build (but do not start) the HTTP server for *app*."""
    handler_class = type("BoundAlexaHandler", (_AlexaHandler,), {"app": app})
    return ThreadingAlexaServer((host, port), handler_class)


def serve(
    host: str,
    port: int,
    app: SkillApp,
    *,
    log_level: int | None = None,
) -> int:
    """Run until Ctrl+C; returns the process exit status."""
    if log_level is not None:
        _log.setLevel(log_level)
    server = make_server(host, port, app)
    bound_host, bound_port = server.server_address[:2]
    _log.info(
        "navig-alexa listening on http://%s:%s%s (health: http://%s:%s%s)",
        bound_host,
        bound_port,
        ALEXA_PATH,
        bound_host,
        bound_port,
        HEALTH_PATH,
    )
    if not app.verification_enabled:
        _log.warning(
            "SIGNATURE VERIFICATION IS OFF — this server must stay on localhost; "
            "never expose it through a tunnel"
        )
    elif not is_loopback_host(str(bound_host)):
        _log.info("bound to %s — verification stays on, as required for a public endpoint",
                  bound_host)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        _log.info("stopping navig-alexa (Ctrl+C)")
    finally:
        server.server_close()
    _log.info("navig-alexa stopped")
    return 0
