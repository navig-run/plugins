"""EbayClient retries only what is safe to resend (PR #757 review)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import requests

from navig_ebay.engine import api
from navig_ebay.engine.models import EbayApiError


class _Session:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def request(self, method, url, **kw):
        self.calls += 1
        out = self.outcomes.pop(0) if self.outcomes else SimpleNamespace(status_code=200, content=b"")
        if isinstance(out, Exception):
            raise out
        return out


def _client(monkeypatch, outcomes):
    monkeypatch.setattr(api, "_sleep_for", lambda attempt: 0)
    monkeypatch.setattr(api.time, "sleep", lambda s: None)
    client = api.EbayClient.__new__(api.EbayClient)
    client.base = "https://api.ebay.test"
    client._headers = lambda extra=None: {}
    client._session = _Session(outcomes)
    return client


def _resp(status):
    return SimpleNamespace(status_code=status, content=b"", json=lambda: {}, text="")


def test_post_read_timeout_is_not_resent(monkeypatch):
    client = _client(monkeypatch, [requests.ReadTimeout("lost response")])
    with pytest.raises(EbayApiError):
        client.request("POST", "/sell/inventory/v1/offer/1/publish", allow=(200,))
    assert client._session.calls == 1


def test_post_5xx_is_not_resent(monkeypatch):
    client = _client(monkeypatch, [_resp(502), _resp(200)])
    with pytest.raises(EbayApiError):
        client.request("POST", "/sell/inventory/v1/offer", allow=(200, 201))
    assert client._session.calls == 1


def test_post_connect_timeout_and_429_are_retried(monkeypatch):
    client = _client(monkeypatch, [requests.ConnectTimeout("no route"), _resp(429), _resp(200)])
    assert client.request("POST", "/sell/inventory/v1/offer", allow=(200,)) == {}
    assert client._session.calls == 3


def test_get_read_timeout_is_retried(monkeypatch):
    client = _client(monkeypatch, [requests.ReadTimeout("slow"), _resp(503), _resp(200)])
    assert client.request("GET", "/sell/inventory/v1/offer", allow=(200,)) == {}
    assert client._session.calls == 3
