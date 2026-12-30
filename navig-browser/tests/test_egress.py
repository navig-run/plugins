"""The egress proxy decides on the address it connects to, not on the name it was given."""

from __future__ import annotations

import asyncio
import contextlib
from ipaddress import IPv4Network

import pytest
from navig_browser.egress import EgressProxy, checked_addresses
from navig_sdk import ssrf
from navig_sdk.ssrf import SsrfBlockedError, SsrfPolicy

DENY = "127.0.0.2"


@contextlib.asynccontextmanager
async def _origin(log: list[bytes]):
    async def serve(reader, writer):
        log.append(await reader.read(65536))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()


async def _send(proxy: EgressProxy, data: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", int(proxy.url.rsplit(":", 1)[1]))
    writer.write(data)
    await writer.drain()
    answer = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    return answer


def test_plain_requests_are_forwarded_without_proxy_headers():
    async def go():
        log: list[bytes] = []
        async with _origin(log) as port, EgressProxy(SsrfPolicy(True)) as proxy:
            answer = await _send(proxy, f"GET http://127.0.0.1:{port}/a?b=1 HTTP/1.1\r\nHost: x\r\n"
                                        "Proxy-Authorization: Basic zzz\r\n\r\n".encode())
            assert proxy.bytes_in > 0
        assert answer.endswith(b"hello")
        assert log[0].startswith(b"GET /a?b=1 HTTP/1.1\r\n") and b"zzz" not in log[0]
    asyncio.run(go())


def test_connect_tunnels_bytes():
    async def go():
        log: list[bytes] = []
        async with _origin(log) as port, EgressProxy(SsrfPolicy(True)) as proxy:
            reader, writer = await asyncio.open_connection("127.0.0.1", int(proxy.url[17:]))
            writer.write(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())
            assert b"200" in await reader.readuntil(b"\r\n\r\n")
            writer.write(b"\x16\x03raw")
            assert (await asyncio.wait_for(reader.read(), 10)).endswith(b"hello")
            writer.close()
        assert log == [b"\x16\x03raw"]
    asyncio.run(go())


@pytest.mark.parametrize("request_line", ["GET http://127.0.0.1:{p}/ HTTP/1.1", "CONNECT 127.0.0.1:{p} HTTP/1.1"])
def test_a_denied_address_is_never_contacted(request_line):
    async def go():
        log: list[bytes] = []
        async with _origin(log) as port, EgressProxy(SsrfPolicy()) as proxy:
            answer = await _send(proxy, request_line.format(p=port).encode() + b"\r\n\r\n")
            assert answer.startswith(b"HTTP/1.1 403") and proxy.denied == 1
        assert log == []
    asyncio.run(go())


@pytest.mark.parametrize("answer", [
    ["93.184.216.34", "10.0.0.5"], ["::1"], ["fe80::1%3"], ["64:ff9b::a9fe:a9fe"], ["2002:7f00:1::"],
    ["::ffff:127.0.0.1"], ["0.0.0.0"], ["169.254.169.254"],
])
def test_one_denied_answer_denies_the_name(monkeypatch, answer):
    monkeypatch.setattr(ssrf, "resolve_host", lambda host: answer if host == "n.test" else [host])
    with pytest.raises(SsrfBlockedError):
        checked_addresses("n.test", SsrfPolicy())


def test_rebinding_cannot_move_the_connection(monkeypatch):
    """The name flips to a denied address after the check; the connection must not follow it."""
    monkeypatch.setattr(ssrf, "_BLOCKED_NETS", (IPv4Network(f"{DENY}/32"),))
    answers = iter([["127.0.0.1"], [DENY], [DENY]])
    monkeypatch.setattr(ssrf, "resolve_host",
                        lambda host: next(answers) if host == "flip.test" else [host])

    async def go():
        log: list[bytes] = []
        async with _origin(log) as port, EgressProxy(SsrfPolicy()) as proxy:
            line = f"GET http://flip.test:{port}/ HTTP/1.1\r\n\r\n".encode()
            assert (await _send(proxy, line)).endswith(b"hello")
            assert (await _send(proxy, line)).startswith(b"HTTP/1.1 403")
        assert len(log) == 1
    asyncio.run(go())


@pytest.mark.parametrize("junk", [b"nonsense\r\n\r\n", b"GET /relative HTTP/1.1\r\n\r\n",
                                  b"GET ftp://a/ HTTP/1.1\r\n\r\n"])
def test_malformed_requests_are_refused(junk):
    async def go():
        async with EgressProxy(SsrfPolicy(True)) as proxy:
            assert (await _send(proxy, junk)).startswith(b"HTTP/1.1 502")
    asyncio.run(go())
