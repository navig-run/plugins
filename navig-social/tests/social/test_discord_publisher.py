"""DiscordPublisher — send-only REST posting (no gateway), honest failures.

The HTTP layer is a fake aiohttp-like session; no network, no real token.
"""

from __future__ import annotations

import json

import pytest

from navig_social.social import publishers as P
from navig_social.social.types import RenderedPost


class _Resp:
    def __init__(self, status: int, payload):
        self.status = status
        self._payload = payload

    async def json(self, content_type=None):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Records every call; answers from a per-URL script."""

    def __init__(self, script):
        self.script = script          # list of (method, url-substring, status, payload)
        self.calls: list[dict] = []
        self.closed = False

    def _answer(self, method, url):
        for i, (m, frag, status, payload) in enumerate(self.script):
            if m == method and frag in url:
                self.script.pop(i)
                return _Resp(status, payload)
        raise AssertionError(f"unexpected {method} {url}")

    def post(self, url, json=None, data=None, headers=None):
        self.calls.append({"method": "POST", "url": url, "json": json, "data": data,
                           "headers": headers})
        return self._answer("POST", url)

    def get(self, url, headers=None, params=None):
        self.calls.append({"method": "GET", "url": url, "headers": headers})
        return self._answer("GET", url)

    async def close(self):
        self.closed = True


@pytest.fixture
def pub(monkeypatch):
    p = P.DiscordPublisher()
    monkeypatch.setattr(p, "token", lambda: "TEST-TOKEN")
    P.DiscordPublisher._targets_cache = None
    return p


def _wire(monkeypatch, p, session):
    async def _s():
        return session
    monkeypatch.setattr(p, "_session", _s)


async def test_text_post_returns_id_and_permalink(pub, monkeypatch):
    s = FakeSession([
        ("POST", "/channels/111/messages", 200, {"id": "999"}),
        ("GET", "/channels/111", 200, {"guild_id": "222"}),
    ])
    _wire(monkeypatch, pub, s)
    r = await pub.publish("111", RenderedPost(text="hello", media=[]))
    assert r.ok and r.id == "999"
    assert r.url == "https://discord.com/channels/222/111/999"
    sent = s.calls[0]
    assert sent["json"]["content"] == "hello"
    assert sent["json"]["allowed_mentions"] == {"parse": []}   # never pings @everyone
    assert sent["headers"]["Authorization"] == "Bot TEST-TOKEN"
    assert s.closed


async def test_long_text_is_split_under_2000(pub, monkeypatch):
    para = "x" * 1500
    text = f"{para}\n\n{para}\n\n{para}"
    s = FakeSession([
        ("POST", "/messages", 200, {"id": "1"}),
        ("POST", "/messages", 200, {"id": "2"}),
        ("POST", "/messages", 200, {"id": "3"}),
        ("GET", "/channels/111", 200, {"guild_id": "222"}),
    ])
    _wire(monkeypatch, pub, s)
    r = await pub.publish("111", RenderedPost(text=text, media=[]))
    assert r.ok and r.id == "1"                     # first message is the receipt
    posts = [c for c in s.calls if c["method"] == "POST"]
    assert len(posts) == 3
    assert all(len(c["json"]["content"]) <= 2000 for c in posts)


async def test_media_rides_on_first_message_as_multipart(pub, monkeypatch, tmp_path):
    img = tmp_path / "card.png"
    img.write_bytes(b"\x89PNGfake")
    s = FakeSession([
        ("POST", "/messages", 200, {"id": "5"}),
        ("GET", "/channels/111", 200, {"guild_id": "222"}),
    ])
    _wire(monkeypatch, pub, s)
    r = await pub.publish("111", RenderedPost(
        text="caption", media=[{"path": str(img), "kind": "photo", "filename": "card.png"}]))
    assert r.ok
    form = s.calls[0]["data"]
    assert form is not None and s.calls[0]["json"] is None
    fields = {f[0]["name"] for f in form._fields}
    assert "payload_json" in fields and "files[0]" in fields
    payload = next(f[2] for f in form._fields if f[0]["name"] == "payload_json")
    assert json.loads(payload)["content"] == "caption"


async def test_unresolvable_media_fails_before_sending(pub, monkeypatch, tmp_path):
    s = FakeSession([])
    _wire(monkeypatch, pub, s)
    r = await pub.publish("111", RenderedPost(
        text="x", media=[{"path": str(tmp_path / "missing.png"), "kind": "photo"}]))
    assert not r.ok and "could not resolve media" in r.error
    assert s.calls == []                             # nothing went out (retry-safe)


async def test_api_error_is_an_honest_failure(pub, monkeypatch):
    s = FakeSession([("POST", "/messages", 403, {"message": "Missing Permissions"})])
    _wire(monkeypatch, pub, s)
    r = await pub.publish("111", RenderedPost(text="hi", media=[]))
    assert not r.ok and r.error == "Missing Permissions"


async def test_partial_split_failure_names_what_went_out(pub, monkeypatch):
    s = FakeSession([
        ("POST", "/messages", 200, {"id": "1"}),
        ("POST", "/messages", 429, {"message": "rate limited"}),
    ])
    _wire(monkeypatch, pub, s)
    r = await pub.publish("111", RenderedPost(text=("y" * 1900 + "\n\n") * 2, media=[]))
    assert not r.ok and "partial: first part sent (1)" in r.error


async def test_non_numeric_target_is_refused(pub):
    r = await pub.publish("#general", RenderedPost(text="hi", media=[]))
    assert not r.ok and "channel id" in r.error


async def test_not_configured_requires_auth(monkeypatch):
    p = P.DiscordPublisher()
    monkeypatch.setattr(p, "token", lambda: None)
    r = await p.publish("111", RenderedPost(text="hi", media=[]))
    assert not r.ok and r.requires_auth


async def test_list_targets_text_channels_only_and_cached(pub, monkeypatch):
    s = FakeSession([
        ("GET", "/users/@me/guilds", 200, [{"id": "g1", "name": "SCHEMA"}]),
        ("GET", "/guilds/g1/channels", 200, [
            {"id": "c2", "name": "news", "type": 5, "position": 2},
            {"id": "c1", "name": "wire", "type": 0, "position": 1},
            {"id": "v1", "name": "voice", "type": 2, "position": 0},   # voice: excluded
        ]),
    ])
    _wire(monkeypatch, pub, s)
    ts = await pub.list_targets()
    assert [(t.target, t.display) for t in ts] == [("c1", "SCHEMA · #wire"),
                                                   ("c2", "SCHEMA · #news")]
    again = await pub.list_targets()               # served from cache, no new calls
    assert again == ts and len(s.calls) == 2


def test_discord_is_registered_builtin():
    assert P.DiscordPublisher in P.BUILTIN_PUBLISHERS


def test_split_text_never_exceeds_limit():
    chunks = P._split_text("word " * 1000, 2000)
    assert all(len(c) <= 2000 for c in chunks) and "".join(chunks).count("word") == 1000
