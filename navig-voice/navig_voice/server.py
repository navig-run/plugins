"""The HTTP surface: OpenAI-compatible chat + a simple ask endpoint.

Routes:

``POST /v1/chat/completions``
    OpenAI-compatible JSON. This is the endpoint Home Assistant's **OpenAI
    Conversation** integration points at, so an Assist pipeline (and any satellite
    behind it, including a rooted Echo Dot running an Assist client) uses NAVIG as
    the conversation agent. Streaming (``stream: true``) is supported as SSE.
``POST /ask``
    ``{"text": "..."}`` → the full three-channel reply (speech, display_text,
    directives, suggestions, intent, skill, language).
``GET /health``
    Liveness and configuration booleans — never the token.
``GET /skills``
    The tool manifests: name, description, accepted intents, data sources, handler
    path, typed slots. The same declaration the rules layer routes by.

The server is stdlib only (``ThreadingHTTPServer``). It binds ``127.0.0.1`` by
default; when it is exposed beyond loopback, ``plugins.voice.server.token`` is checked on
every data endpoint and it is refused (401) without the matching bearer token.
Request bodies are never logged.
"""

from __future__ import annotations

import hmac
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import urlsplit

from navig_voice import __version__, paths
from navig_voice.config import VoiceConfig
from navig_voice.engine import VoiceEngine

_log = logging.getLogger(__name__)

CHAT_PATH = "/v1/chat/completions"
ASK_PATH = "/ask"
HEALTH_PATH = "/health"
SKILLS_PATH = "/skills"
INDEX_PATH = "/"
MAX_BODY_BYTES = 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 60.0
APOLOGY = "Sorry, something went wrong on the NAVIG side. Try again in a moment."


@dataclass
class HttpResult:
    """A transport-free route result, so tests can call the app directly."""

    status: int
    payload: dict[str, Any] | None = None
    sse: list[dict[str, Any]] | None = None
    headers: dict[str, str] = field(default_factory=dict)


def _estimated_tokens(text: str) -> int:
    """A rough token count (4 characters per token) — labelled as an estimate."""
    return max(1, (len(text) + 3) // 4)


def _openai_error(
    status: int,
    message: str,
    *,
    type_: str = "invalid_request_error",
    param: str | None = None,
    code: str | None = None,
) -> HttpResult:
    return HttpResult(
        status,
        {
            "error": {
                "message": message,
                "type": type_,
                "param": param,
                "code": code,
            }
        },
    )


def _last_user_text(messages: Any) -> str:
    """The last user message's text, whether content is a string or text parts."""
    if not isinstance(messages, list):
        return ""
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                part.get("text")
                for part in content
                if isinstance(part, dict)
                and part.get("type") in ("text", "input_text")
                and isinstance(part.get("text"), str)
            ]
            return "\n".join(str(part) for part in parts)
    return ""


SERVER_ALLOW = frozenset({"home", "timers"})


class ChatApp:
    """Routing, auth and response shaping, independent of the socket layer."""

    def __init__(
        self,
        *,
        engine: VoiceEngine | None = None,
        config: VoiceConfig | None = None,
        auth_token: str | None = None,
        clock: Any = None,
    ) -> None:
        self.config = config or (engine.config if engine is not None else VoiceConfig.load())
        self.engine = engine or VoiceEngine.from_config(self.config)
        if self.engine.device is None:
            # A satellite is whoever stands next to it. Notes, PC, media and AI need a
            # speaker the owner set up; this endpoint keeps what it always offered.
            self.engine.allow = SERVER_ALLOW
        self.auth_token = (
            self.config.auth_token if auth_token is None else str(auth_token)
        ).strip()
        self._clock = clock or time.time
        self.started = time.monotonic()
        self.requests = 0
        self._lock = threading.Lock()

    @property
    def auth_required(self) -> bool:
        return bool(self.auth_token)

    # ── routing ──────────────────────────────────────────────────────────

    def handle(
        self, method: str, path: str, headers: Mapping[str, str], body: bytes
    ) -> HttpResult:
        """Answer one request, whatever happens. Pure: no sockets, directly testable."""
        self.requests += 1
        route = urlsplit(path).path or "/"
        try:
            return self._route(method, route, headers, body)
        except Exception as exc:  # noqa: BLE001 - the caller must get an answer, not a dead line
            _log.error("%s %s failed: %s", method, route, type(exc).__name__, exc_info=exc)
            message = "the voice server could not answer; see its log"
            if route == CHAT_PATH:
                return _openai_error(500, message, type_="server_error")
            return HttpResult(500, {"ok": False, "error": message})

    def _route(
        self, method: str, route: str, headers: Mapping[str, str], body: bytes
    ) -> HttpResult:
        lowered = {str(key).lower(): str(value) for key, value in dict(headers).items()}
        if route == CHAT_PATH:
            if method != "POST":
                return _openai_error(405, "method not allowed")
            return self.chat_completions(lowered, body)
        if route == ASK_PATH:
            if method != "POST":
                return HttpResult(405, {"ok": False, "error": "method not allowed"})
            return self.ask(lowered, body)
        if route == HEALTH_PATH:
            if method not in ("GET", "HEAD"):
                return HttpResult(405, {"ok": False, "error": "method not allowed"})
            return HttpResult(200, self.health())
        if route == SKILLS_PATH:
            if method not in ("GET", "HEAD"):
                return HttpResult(405, {"ok": False, "error": "method not allowed"})
            return self.skills(lowered)
        if route == INDEX_PATH:
            if method not in ("GET", "HEAD"):
                return HttpResult(405, {"ok": False, "error": "method not allowed"})
            return HttpResult(200, self.index())
        return HttpResult(404, {"ok": False, "error": "not found"})

    # ── shared ───────────────────────────────────────────────────────────

    def _authorized(self, headers: Mapping[str, str]) -> bool:
        if not self.auth_token:
            return True
        supplied = str(headers.get("authorization") or "")
        expected = f"Bearer {self.auth_token}"
        # Bytes: compare_digest refuses text outside ASCII. Header bytes arrive as latin-1.
        return hmac.compare_digest(
            supplied.encode("latin-1", "replace"), expected.encode("utf-8")
        ) or hmac.compare_digest(supplied.encode("utf-8", "replace"), expected.encode("utf-8"))

    def _turn(self, text: str, language: str | None = None) -> Any:
        with self._lock:
            return self.engine.ask(text, language)

    # ── endpoints ────────────────────────────────────────────────────────

    def health(self) -> dict[str, Any]:
        """Liveness — booleans and paths only, never the token."""
        return {
            "ok": True,
            "service": "navig-voice",
            "version": __version__,
            "model": self.config.model,
            "auth_required": self.auth_required,
            "languages": ["en", "fr", "ru"],
            "skills": len(self.engine.skills()),
            "requests": self.requests,
            "uptime_s": round(time.monotonic() - self.started, 1),
            "paths": paths.describe(),
        }

    def skills(self, headers: Mapping[str, str] | None = None) -> HttpResult:
        if headers is not None and not self._authorized(headers):
            return HttpResult(401, {"ok": False, "error": "unauthorized"})
        return HttpResult(
            200,
            {
                "ok": True,
                "model": self.config.model,
                "languages": ["en", "fr", "ru"],
                "skills": self.engine.skills(),
                "endpoints": {
                    "chat": CHAT_PATH,
                    "ask": ASK_PATH,
                    "health": HEALTH_PATH,
                    "skills": SKILLS_PATH,
                },
            },
        )

    def index(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "navig-voice",
            "version": __version__,
            "endpoints": [CHAT_PATH, ASK_PATH, HEALTH_PATH, SKILLS_PATH],
            "hint": (
                "Point Home Assistant's OpenAI Conversation integration at "
                "http://<host>:<port>/v1 with api key = the voice server token"
            ),
        }

    def ask(self, headers: Mapping[str, str], body: bytes) -> HttpResult:
        if not self._authorized(headers):
            return HttpResult(401, {"ok": False, "error": "unauthorized"})
        parsed = _parse_json_object(body)
        if isinstance(parsed, HttpResult):
            return parsed
        confirm = parsed.get("confirm")
        if isinstance(confirm, str) and confirm.strip():
            with self._lock:
                reply = self.engine.confirm(confirm.strip())
            return HttpResult(200, reply.as_dict())
        text = parsed.get("text") or parsed.get("query") or parsed.get("utterance")
        if not isinstance(text, str) or not text.strip():
            return HttpResult(
                400, {"ok": False, "error": "body must contain a non-empty 'text' string"}
            )
        language = parsed.get("language")
        if isinstance(language, str) and language.strip().lower() not in ("", "auto"):
            language = language.strip().lower()
        else:
            language = None
        reply = self._turn(text.strip(), language)
        payload = reply.as_dict()
        payload["ok"] = bool(reply.ok)
        return HttpResult(200, payload)

    # ── OpenAI-compatible chat ───────────────────────────────────────────

    def chat_completions(self, headers: Mapping[str, str], body: bytes) -> HttpResult:
        if not self._authorized(headers):
            return _openai_error(
                401,
                "invalid API key",
                type_="invalid_request_error",
                code="invalid_api_key",
            )
        parsed = _parse_json_object(body)
        if isinstance(parsed, HttpResult):
            return parsed
        messages = parsed.get("messages")
        text = _last_user_text(messages).strip()
        if not text:
            return _openai_error(
                400,
                "messages must contain a user message with text content",
                param="messages",
            )
        requested_model = parsed.get("model")
        model = (
            str(requested_model).strip()
            if isinstance(requested_model, str) and requested_model.strip()
            else self.config.model
        )
        reply = self._turn(text)
        content = reply.written()
        completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created = int(self._clock())
        streaming = bool(parsed.get("stream"))
        prompt_tokens = _estimated_tokens(json.dumps(messages, ensure_ascii=False))
        completion_tokens = _estimated_tokens(content)
        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
        if streaming:
            return HttpResult(
                200,
                sse=self._stream_chunks(
                    completion_id, created, model, content, reply
                ),
            )
        return HttpResult(
            200,
            {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                        "logprobs": None,
                    }
                ],
                "usage": usage,
            },
        )

    @staticmethod
    def _stream_chunks(
        completion_id: str,
        created: int,
        model: str,
        content: str,
        reply: Any,
    ) -> list[dict[str, Any]]:
        base = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
        }

        def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
            return {
                **base,
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": finish, "logprobs": None}
                ],
            }

        del reply  # the metadata rides on /ask; OpenAI chunks stay spec-shaped
        return [
            chunk({"role": "assistant"}),
            chunk({"content": content}),
            chunk({}, "stop"),
        ]


def _parse_json_object(body: bytes) -> dict[str, Any] | HttpResult:
    if not body:
        return _openai_error(400, "empty request body")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _openai_error(400, "request body is not valid JSON")
    if not isinstance(payload, dict):
        return _openai_error(400, "request body must be a JSON object")
    return payload


# ── socket layer ─────────────────────────────────────────────────────────


class _VoiceHandler(BaseHTTPRequestHandler):
    """Thin HTTP adapter over :class:`ChatApp`."""

    server_version = "navig-voice"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = REQUEST_TIMEOUT_SECONDS  # a silent client must not hold a thread for ever
    app: ChatApp

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler naming
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        body = b""
        if method != "POST" and (
            self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding")
        ):
            self.close_connection = True  # an unread body would be taken for the next request
        if method == "POST":
            try:
                length = int(self.headers.get("Content-Length") or "")
            except (TypeError, ValueError):
                self.close_connection = True
                self._send_json(411, {"ok": False, "error": "Content-Length required"})
                return
            if length < 0 or length > MAX_BODY_BYTES:
                self.close_connection = True
                self._send_json(413, {"ok": False, "error": "request body too large"})
                return
            body = self.rfile.read(length)
        headers = {str(key).lower(): str(value) for key, value in self.headers.items()}
        result = self.app.handle(method, self.path, headers, body)
        if result.sse is not None:
            self._send_sse(result)
            return
        self._send_json(
            result.status,
            result.payload if result.payload is not None else {},
            head=(method == "HEAD"),
        )

    def _send_json(self, status: int, payload: dict[str, Any], *, head: bool = False) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if not head:
            self._write(data)

    def _send_sse(self, result: HttpResult) -> None:
        self.send_response(result.status)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        for chunk in result.sse or []:
            line = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            self._write(line.encode("utf-8"))
        self._write(b"data: [DONE]\n\n")
        self.close_connection = True

    def _write(self, data: bytes) -> None:
        try:
            self.wfile.write(data)
            self.wfile.flush()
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


class ThreadingVoiceServer(ThreadingHTTPServer):
    """A threaded server with reuse and daemon request threads."""

    daemon_threads = True
    allow_reuse_address = True


def make_server(host: str, port: int, app: ChatApp) -> ThreadingVoiceServer:
    """Build (but do not start) the HTTP server for *app*."""
    handler_class = type("BoundVoiceHandler", (_VoiceHandler,), {"app": app})
    return ThreadingVoiceServer((host, port), handler_class)


def serve(host: str, port: int, app: ChatApp, *, log_level: int | None = None) -> int:
    """Run until Ctrl+C; returns the process exit status."""
    if log_level is not None:
        _log.setLevel(log_level)
    server = make_server(host, port, app)
    bound_host, bound_port = server.server_address[:2]
    _log.info(
        "navig-voice listening on http://%s:%s (OpenAI base URL http://%s:%s/v1)",
        bound_host, bound_port, bound_host, bound_port,
    )
    if not app.auth_required and bound_host not in ("127.0.0.1", "::1", "localhost"):
        _log.warning(
            "serving on %s with NO token — anyone on this network can control the house. "
            "Set plugins.voice.server.token before exposing the endpoint.",
            bound_host,
        )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        _log.info("stopping navig-voice (Ctrl+C)")
    finally:
        server.server_close()
    _log.info("navig-voice stopped")
    return 0


__all__ = [
    "ASK_PATH",
    "CHAT_PATH",
    "ChatApp",
    "HEALTH_PATH",
    "HttpResult",
    "INDEX_PATH",
    "MAX_BODY_BYTES",
    "SKILLS_PATH",
    "ThreadingVoiceServer",
    "make_server",
    "serve",
]
