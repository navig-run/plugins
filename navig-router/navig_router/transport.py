"""HTTP transport — the only place the router talks to a provider.

``httpx`` is imported inside the methods so the plugin imports on a host without
it, and the two methods are deliberately narrow (``post_json``, ``stream_sse``)
so tests can substitute a fake transport without patching httpx itself.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class HttpResponse:
    status: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)


class ProviderHTTPError(RuntimeError):
    """A provider answered with an error, or the call never reached it."""

    def __init__(self, status: int, message: str, *, code: str = "",
                 retry_after: float | None = None,
                 body: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.code = code
        self.retry_after = retry_after
        self.body = body or {}

    @property
    def retryable(self) -> bool:
        return self.status in (408, 409, 425, 429) or self.status >= 500

    def __str__(self) -> str:
        return f"{self.status} {self.code or 'provider_error'}: {self.message}"


class HttpTransport:
    """A minimal httpx wrapper: JSON calls and SSE streams."""

    def __init__(self, *, client: Any | None = None) -> None:
        self._client = client
        self._owned: Any | None = None
        self._lock = threading.Lock()

    async def post_json(self, url: str, headers: dict[str, str], payload: dict[str, Any],
                        *, timeout: float = 120.0, connect_timeout: float = 15.0,
                        ) -> HttpResponse:
        httpx = _httpx()
        client = self._acquire(httpx, timeout=timeout, connect_timeout=connect_timeout)
        try:
            response = await client.post(
                url,
                headers={
                    **headers,
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=_timeout(httpx, timeout, connect_timeout),
            )
        except httpx.TimeoutException as exc:
            raise ProviderHTTPError(504, "the provider did not answer before the timeout",
                                    code="timeout") from exc
        except httpx.HTTPError as exc:
            raise ProviderHTTPError(
                502, f"the provider could not be reached ({type(exc).__name__})",
                code="connection") from exc
        body = _decode_json(response.content)
        if response.status_code >= 400:
            raise _error_from(response.status_code, body, response.headers)
        if body is None:
            raise ProviderHTTPError(502, "the provider returned a non-JSON body",
                                    code="invalid_response")
        return HttpResponse(status=response.status_code, body=body,
                            headers={str(k).lower(): str(v) for k, v in response.headers.items()})

    async def get_json(self, url: str, headers: dict[str, str], *,
                       timeout: float = 20.0, connect_timeout: float = 10.0,
                       ) -> HttpResponse:
        httpx = _httpx()
        client = self._acquire(httpx, timeout=timeout, connect_timeout=connect_timeout)
        try:
            response = await client.get(
                url, headers={**headers, "Accept": "application/json"},
                timeout=_timeout(httpx, timeout, connect_timeout))
        except httpx.TimeoutException as exc:
            raise ProviderHTTPError(504, "the provider did not answer before the timeout",
                                    code="timeout") from exc
        except httpx.HTTPError as exc:
            raise ProviderHTTPError(
                502, f"the provider could not be reached ({type(exc).__name__})",
                code="connection") from exc
        body = _decode_json(response.content) or {}
        if response.status_code >= 400:
            raise _error_from(response.status_code, body, response.headers)
        return HttpResponse(status=response.status_code, body=body,
                            headers={str(k).lower(): str(v) for k, v in response.headers.items()})

    async def stream_sse(self, url: str, headers: dict[str, str], payload: dict[str, Any],
                         *, timeout: float = 120.0, connect_timeout: float = 15.0,
                         ) -> AsyncIterator[tuple[str | None, str]]:
        """Yield ``(event, data)`` pairs. Errors before the first line raise."""
        httpx = _httpx()
        client = self._acquire(httpx, timeout=timeout, connect_timeout=connect_timeout)
        try:
            async with client.stream(
                "POST",
                url,
                headers={
                    **headers,
                    "Accept": "text/event-stream",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=_timeout(httpx, timeout, connect_timeout),
            ) as response:
                if response.status_code >= 400:
                    raw = await response.aread()
                    raise _error_from(response.status_code, _decode_json(raw), response.headers)
                async for event, data in parse_sse(response.aiter_lines()):
                    yield event, data
        except httpx.TimeoutException as exc:
            raise ProviderHTTPError(504, "the provider stream timed out", code="timeout") from exc
        except httpx.HTTPError as exc:
            raise ProviderHTTPError(
                502, f"the provider stream was interrupted ({type(exc).__name__})",
                code="connection") from exc

    def _acquire(self, httpx: Any, *, timeout: float, connect_timeout: float) -> Any:
        """Reuse one connection pool — a TLS handshake per call is not free."""
        if self._client is not None:
            return self._client
        with self._lock:
            if self._owned is None:
                self._owned = httpx.AsyncClient(
                    timeout=_timeout(httpx, timeout, connect_timeout),
                    follow_redirects=True,
                )
            return self._owned

    async def aclose(self) -> None:
        with self._lock:
            client, self._owned = self._owned, None
        if client is not None:
            await client.aclose()


async def parse_sse(lines: Any) -> AsyncIterator[tuple[str | None, str]]:
    """Parse an SSE byte/line stream into ``(event, data)`` pairs.

    Accepts ``data:`` lines, multi-line data, comments, and providers that emit
    bare JSON lines instead of SSE. Blank keepalives are skipped.
    """
    event: str | None = None
    data: list[str] = []
    async for raw in lines:
        line = str(raw).rstrip("\r")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = None, []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[6:].strip() or None
        elif line.startswith("data:"):
            data.append(line[5:].strip())
        elif line.lstrip().startswith(("{", "[")):
            data.append(line.strip())
    if data:
        yield event, "\n".join(data)


def sse_data(line: str) -> Any:
    """Decode one SSE data payload; ``[DONE]`` becomes the string ``[DONE]``."""
    text = line.strip()
    if not text:
        return None
    if text == "[DONE]":
        return "[DONE]"
    try:
        return json.loads(text)
    except ValueError:
        return None


def _timeout(httpx: Any, timeout: float, connect_timeout: float) -> Any:
    """httpx wants a Timeout object when connect and read differ."""
    return httpx.Timeout(timeout, connect=min(float(connect_timeout), float(timeout)))


def _httpx() -> Any:
    try:
        import httpx  # noqa: PLC0415 — lazy so the package imports without a daemon
    except ImportError as exc:  # pragma: no cover - navig depends on httpx
        raise ProviderHTTPError(500, "httpx is not installed — pip install httpx",
                                code="transport_unavailable") from exc
    return httpx


def _decode_json(raw: bytes) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _error_from(status: int, payload: dict[str, Any] | None,
                headers: Any) -> ProviderHTTPError:
    message = ""
    code = ""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or error.get("detail") or "")
            code = str(error.get("code") or error.get("type") or "")
        elif isinstance(error, str):
            message = error
        message = message or str(payload.get("message") or "")
        code = code or str(payload.get("code") or "")
    message = message or f"provider returned HTTP {status}"
    retry_after = None
    try:
        raw_retry = headers.get("retry-after") if headers else None
        if raw_retry not in (None, ""):
            retry_after = max(0.0, float(raw_retry))
    except (TypeError, ValueError):
        retry_after = None
    return ProviderHTTPError(status, message[:500], code=code or "provider_error",
                             retry_after=retry_after, body=payload or {})
