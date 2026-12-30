"""HTTP surface — the gateway routes clients actually point at.

``POST /v1/chat/completions``     OpenAI-compatible, SSE streaming
``POST /v1/messages``             Anthropic-compatible shim (Claude Code)
``POST /v1/messages/count_tokens`` the estimate Claude Code asks for
``GET  /v1/models``               the alias registry (both response shapes)
``GET  /router/health``           per-provider reachability, never a secret

Every route is gated on the ``router`` module with core's ``requires_module``
(live on/off, fails closed) and authenticated with the router's own token — the
gateway's deck key is deliberately not accepted.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

try:
    from aiohttp import web
except ImportError:  # pragma: no cover — the plugin imports without a daemon
    web = None  # type: ignore[assignment]

from . import convert, service
from .config import ConfigError, normalize_strategy
from .redact import redact_text
from .types import RouterError

logger = logging.getLogger(__name__)

BASE = ""
ROUTES: tuple[tuple[str, str, str], ...] = (
    ("POST", "/v1/chat/completions", "handle_chat_completions"),
    ("POST", "/v1/messages", "handle_messages"),
    ("POST", "/v1/messages/count_tokens", "handle_count_tokens"),
    ("GET", "/v1/models", "handle_models"),
    ("GET", "/router/health", "handle_health"),
)


# ── errors ──────────────────────────────────────────────────────────────────


def _openai_error(exc: RouterError) -> tuple[dict[str, Any], dict[str, str]]:
    error_type = {
        400: "invalid_request_error",
        401: "invalid_request_error",
        403: "invalid_request_error",
        404: "invalid_request_error",
        429: "rate_limit_error",
    }.get(exc.status, "api_error" if exc.status >= 500 else "invalid_request_error")
    payload: dict[str, Any] = {
        "error": {
            "message": exc.message,
            "type": error_type,
            "code": exc.code,
            "param": None,
        }
    }
    headers: dict[str, str] = {}
    if exc.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if exc.details:
        payload["error"]["details"] = exc.details
    return payload, headers


def _anthropic_error(exc: RouterError) -> tuple[dict[str, Any], dict[str, str]]:
    error_type = {
        400: "invalid_request_error",
        401: "authentication_error",
        403: "permission_error",
        404: "not_found_error",
        429: "rate_limit_error",
    }.get(exc.status, "api_error")
    payload = {
        "type": "error",
        "error": {"type": error_type, "message": exc.message},
    }
    return payload, ({"WWW-Authenticate": "Bearer"} if exc.status == 401 else {})


def _error_response(exc: RouterError, *, api: str) -> web.Response:
    payload, headers = (_anthropic_error if api == "anthropic" else _openai_error)(exc)
    return web.json_response(payload, status=exc.status, headers=headers)


def _handle(api: str) -> Callable:
    """Map domain errors onto the endpoint's own error shape."""

    def decorator(fn: Callable) -> Callable:
        async def wrapped(request: web.Request) -> web.Response:
            try:
                return await fn(request)
            except RouterError as exc:
                return _error_response(exc, api=api)
            except ConfigError as exc:
                return _error_response(
                    RouterError(500, "config_invalid", str(exc)), api=api)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — never leak an internal path to a client
                logger.exception("router: %s failed", getattr(fn, "__name__", "handler"))
                return _error_response(
                    RouterError(500, "internal_error", redact_text(str(exc)) or "internal error"),
                    api=api,
                )

        wrapped.__name__ = getattr(fn, "__name__", "handler")
        return wrapped

    return decorator


# ── shared request helpers ──────────────────────────────────────────────────


def _body_limit() -> int:
    try:
        return service.get_router().settings.max_body_bytes
    except Exception:  # noqa: BLE001
        return 10 * 1024 * 1024


async def _json_body(request: web.Request) -> dict[str, Any]:
    length = request.content_length
    if length is not None and length > _body_limit():
        raise RouterError(413, "body_too_large", "the request body is too large")
    try:
        payload = await request.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise RouterError(400, "invalid_json", "the request body is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise RouterError(400, "invalid_json", "the request body must be a JSON object")
    return payload


def _body_router(body: dict[str, Any]) -> dict[str, Any]:
    router = body.get("router")
    return router if isinstance(router, dict) else {}


def _strategy(request: web.Request, body: dict[str, Any]) -> str | None:
    raw = (
        request.headers.get("x-router-strategy")
        or request.headers.get("x-navig-router-strategy")
        or _body_router(body).get("strategy")
    )
    if not raw:
        return None
    try:
        return normalize_strategy(str(raw))
    except ConfigError as exc:
        raise RouterError(400, "invalid_strategy", str(exc)) from exc


def _allow_fallback(request: web.Request, body: dict[str, Any]) -> bool:
    header = str(request.headers.get("x-router-fallbacks") or "").strip().lower()
    if header in ("off", "false", "0", "no"):
        return False
    no_fallback = str(request.headers.get("x-router-no-fallback") or "").strip().lower()
    if no_fallback in ("1", "true", "yes", "on"):
        return False
    router = _body_router(body)
    return not (router.get("fallbacks") is False or router.get("fallback") is False)


def _request_id(request: web.Request) -> str:
    supplied = str(request.headers.get("x-request-id") or "").strip()
    return supplied[:64] if supplied else uuid.uuid4().hex[:12]


def _client(request: web.Request) -> str:
    return redact_text(request.headers.get("user-agent") or "", limit=120)


def _authorize(request: web.Request, *, api: str) -> web.Response | None:
    router = service.get_router()
    auth = service.get_auth(router)
    allowed, method = auth.verify(
        request.headers, vault_token=service.vault_token(router))
    if allowed:
        request["router_auth"] = method  # type: ignore[index]
        return None
    reason = (
        "missing router token — send `Authorization: Bearer <token>` or `x-api-key`; "
        "mint one with `navig router keys init`"
        if method == "missing"
        else "invalid router token — mint a new one with `navig router keys init`"
    )
    return _error_response(RouterError(401, "invalid_api_key", reason), api=api)


def _require_messages(body: dict[str, Any], *, api: str) -> None:
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise RouterError(400, "messages_required", "messages must be a non-empty array")


def _response(body: dict[str, Any]) -> web.Response:
    response = web.json_response(body)
    response.headers["x-navig-router"] = "1"
    return response


def _sse(payload: Any, *, event: str | None = None) -> bytes:
    data = json.dumps(payload, ensure_ascii=False)
    prefix = f"event: {event}\n" if event else ""
    return f"{prefix}data: {data}\n\n".encode()


async def _chain(first: dict[str, Any],
                 rest: AsyncIterator[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
    yield first
    async for chunk in rest:
        yield chunk


async def _open_stream(router: Any, body: dict[str, Any], plan: Any, *,
                       request: web.Request) -> tuple[Any, dict[str, Any] | None]:
    """Prefetch the first chunk so an all-providers failure is still an HTTP error."""
    stream = router.stream(
        body, plan=plan, request_id=_request_id(request), client=_client(request))
    try:
        first = await anext(stream)
    except StopAsyncIteration:  # pragma: no cover - a provider always sends something
        raise RouterError(
            502, "empty_stream", "the provider returned an empty stream") from None
    return stream, first


def _stream_headers() -> dict[str, str]:
    return {
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache, no-transform",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }


# ── OpenAI: /v1/chat/completions ────────────────────────────────────────────


@_handle("openai")
async def handle_chat_completions(request: web.Request) -> web.Response:
    auth_error = _authorize(request, api="openai")
    if auth_error is not None:
        return auth_error
    body = await _json_body(request)
    _require_messages(body, api="openai")

    router = service.get_router()
    strategy = _strategy(request, body)
    allow_fallback = _allow_fallback(request, body)
    plan = router.plan(
        str(body.get("model") or ""),
        strategy=strategy,
        allow_fallback=allow_fallback,
        body=body,
    )
    if body.get("stream"):
        return await _stream_openai(request, router, body, plan)
    outcome = await router.complete_plan(
        body, plan, request_id=_request_id(request), client=_client(request))
    return _response(outcome.response)


async def _stream_openai(request: web.Request, router: Any, body: dict[str, Any],
                         plan: Any) -> web.Response:
    stream, first = await _open_stream(router, body, plan, request=request)
    response = web.StreamResponse(status=200, headers=_stream_headers())
    await response.prepare(request)
    try:
        if first is not None:
            await response.write(_sse(first))
        async for chunk in stream:
            await response.write(_sse(chunk))
        await response.write(b"data: [DONE]\n\n")
    except RouterError as exc:
        payload, _ = _openai_error(exc)
        await _safe_write(response, _sse(payload) + b"data: [DONE]\n\n")
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    finally:
        await _safe_eof(response)
    return response


# ── Anthropic: /v1/messages ─────────────────────────────────────────────────


@_handle("anthropic")
async def handle_messages(request: web.Request) -> web.Response:
    auth_error = _authorize(request, api="anthropic")
    if auth_error is not None:
        return auth_error
    body = await _json_body(request)
    _require_messages(body, api="anthropic")

    router = service.get_router()
    if body.get("max_tokens") in (None, ""):
        body["max_tokens"] = router.settings.max_tokens_default
    canonical = convert.anthropic_to_openai_request(body)
    canonical["model"] = str(body.get("model") or "")
    strategy = _strategy(request, body)
    allow_fallback = _allow_fallback(request, body)
    plan = router.plan(
        canonical["model"], strategy=strategy, allow_fallback=allow_fallback, body=canonical)
    if body.get("stream"):
        return await _stream_anthropic(request, router, body, canonical, plan)
    outcome = await router.complete_plan(
        canonical, plan, request_id=_request_id(request), client=_client(request))
    return _response(convert.openai_to_anthropic_response(
        outcome.response, plan.requested_model))


async def _stream_anthropic(request: web.Request, router: Any, body: dict[str, Any],
                            canonical: dict[str, Any], plan: Any) -> web.Response:
    stream, first = await _open_stream(router, canonical, plan, request=request)
    response = web.StreamResponse(status=200, headers=_stream_headers())
    await response.prepare(request)
    try:
        chunks = _chain(first, stream) if first is not None else stream
        events = convert.canonical_to_anthropic_events(
            chunks,
            plan.requested_model,
            input_tokens=convert.count_input_tokens(body),
        )
        async for event, payload in events:
            await response.write(_sse(payload, event=event))
    except RouterError as exc:
        payload, _ = _anthropic_error(exc)
        await _safe_write(response, _sse(payload, event="error"))
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    finally:
        await _safe_eof(response)
    return response


@_handle("anthropic")
async def handle_count_tokens(request: web.Request) -> web.Response:
    auth_error = _authorize(request, api="anthropic")
    if auth_error is not None:
        return auth_error
    body = await _json_body(request)
    _require_messages(body, api="anthropic")
    return _response({"input_tokens": convert.count_input_tokens(body)})


# ── listing & health ────────────────────────────────────────────────────────


@_handle("openai")
async def handle_models(request: web.Request) -> web.Response:
    anthropic_shape = bool(request.headers.get("anthropic-version"))
    auth_error = _authorize(request, api="anthropic" if anthropic_shape else "openai")
    if auth_error is not None:
        return auth_error
    router = service.get_router()
    include = str(request.query.get("include") or "").lower()
    include_providers = include in ("providers", "all") or request.query.get("providers") in (
        "1", "true")
    entries = router.model_entries(include_providers=include_providers)
    if anthropic_shape:
        payload = {
            "data": entries,
            "has_more": False,
            "first_id": entries[0]["id"] if entries else None,
            "last_id": entries[-1]["id"] if entries else None,
        }
    else:
        payload = {"object": "list", "data": entries}
    return _response(payload)


@_handle("openai")
async def handle_health(request: web.Request) -> web.Response:
    router = service.get_router()
    refresh = request.query.get("refresh") in ("1", "true", "yes")
    data = await router.health(refresh=refresh)
    return web.json_response({"ok": True, "data": data})


# ── registration ────────────────────────────────────────────────────────────


def register(app: web.Application) -> None:
    """Mount every route, gated on the ``router`` module being enabled."""
    from navig.modules.gate import requires_module  # noqa: PLC0415

    gate = requires_module("router")
    handlers = {
        "handle_chat_completions": handle_chat_completions,
        "handle_messages": handle_messages,
        "handle_count_tokens": handle_count_tokens,
        "handle_models": handle_models,
        "handle_health": handle_health,
    }
    for method, path, name in ROUTES:
        handler = gate(handlers[name])
        full = f"{BASE}{path}"
        if method == "GET":
            app.router.add_get(full, handler)
        elif method == "POST":
            app.router.add_post(full, handler)
        else:  # pragma: no cover - the table above is fixed
            raise ValueError(f"unsupported method {method}")
    app.on_cleanup.append(_close_transport)
    logger.debug("navig-router: %d routes mounted", len(ROUTES))


async def _close_transport(_app: web.Application) -> None:
    try:
        await service.aclose_router()
    except Exception as exc:  # noqa: BLE001 — shutdown must not fail on a cleanup
        logger.debug("navig-router: transport cleanup skipped (%s)", type(exc).__name__)


def routes_snapshot() -> list[dict[str, str]]:
    return [{"method": method, "path": f"{BASE}{path}"} for method, path, _ in ROUTES]


async def _safe_write(response: web.StreamResponse, data: bytes) -> None:
    try:
        await response.write(data)
    except (ConnectionResetError, RuntimeError):  # pragma: no cover - client vanished
        logger.debug("router: client disconnected while streaming an error")


async def _safe_eof(response: web.StreamResponse) -> None:
    with contextlib.suppress(ConnectionResetError, RuntimeError):  # pragma: no cover
        await response.write_eof()
