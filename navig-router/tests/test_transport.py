"""The httpx adapter: error parsing, timeout objects and JSON calls without a socket."""

from __future__ import annotations

import json

import pytest
from navig_router.transport import (
    HttpTransport,
    ProviderHTTPError,
    _error_from,
    _timeout,
)


def test_timeout_is_an_httpx_timeout_object_with_a_separate_connect_budget():
    import httpx

    value = _timeout(httpx, 120, 15)
    assert isinstance(value, httpx.Timeout)
    assert value.connect == 15
    assert value.read == 120


def test_openai_error_shape_is_parsed():
    error = _error_from(429, {"error": {"message": "slow down", "type": "rate_limit_error",
                                        "code": "rate_limit_exceeded"}},
                        {"retry-after": "2.5"})
    assert error.status == 429
    assert error.code == "rate_limit_exceeded"
    assert error.message == "slow down"
    assert error.retry_after == 2.5
    assert error.retryable is True


def test_anthropic_error_shape_is_parsed():
    error = _error_from(401, {"type": "error", "error": {
        "type": "authentication_error", "message": "invalid x-api-key"}}, {})
    assert error.code == "authentication_error"
    assert error.message == "invalid x-api-key"
    assert error.retryable is False


def test_retryable_classification():
    assert ProviderHTTPError(500, "x").retryable is True
    assert ProviderHTTPError(502, "x").retryable is True
    assert ProviderHTTPError(408, "x").retryable is True
    assert ProviderHTTPError(400, "x").retryable is False
    assert ProviderHTTPError(401, "x").retryable is False
    assert ProviderHTTPError(404, "x").retryable is False


class _Response:
    def __init__(self, status: int, body: dict) -> None:
        self.status_code = status
        self.content = json.dumps(body).encode()
        self.headers = {"content-type": "application/json"}

    @property
    def status(self) -> int:
        return self.status_code


class _Client:
    def __init__(self, response: _Response) -> None:
        self.response = response
        self.calls: list[dict] = []

    async def post(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return self.response

    async def get(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return self.response


async def test_post_json_uses_the_injected_client_and_returns_the_body():
    client = _Client(_Response(200, {"ok": True}))
    transport = HttpTransport(client=client)
    response = await transport.post_json(
        "https://example.test/v1/chat/completions", {"Authorization": "Bearer x"},
        {"model": "m"}, timeout=5, connect_timeout=2)
    assert response.body == {"ok": True}
    assert client.calls[0]["headers"]["Authorization"] == "Bearer x"
    assert client.calls[0]["headers"]["Content-Type"] == "application/json"


async def test_a_non_json_200_is_an_invalid_response():
    client = _Client(_Response(200, {"ok": True}))
    client.response.content = b"not json"
    transport = HttpTransport(client=client)
    with pytest.raises(ProviderHTTPError) as caught:
        await transport.post_json("https://example.test", {}, {})
    assert caught.value.code == "invalid_response"
    assert caught.value.status == 502
