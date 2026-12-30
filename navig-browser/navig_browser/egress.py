"""Loopback egress proxy: the SSRF policy applied to every connection a browser opens.

``ssrf_guard`` intercepts requests through Playwright's ``route()``. Playwright calls a route
handler for the FIRST request of a redirect chain only, and never for a WebSocket, so a public
page that answers ``302 Location: http://169.254.169.254/`` was followed. That was measured with
Chromium: document, image, frame and ``fetch`` redirects and ``ws://`` all reached a denied host.

A browser launched with this proxy has no other way out for TCP traffic, so the check sits where
the connection is made. The proxy resolves the host once, checks EVERY address, and connects to an
address it checked, which also closes the DNS-rebinding window between a preflight and the real
connection. It binds 127.0.0.1 on an ephemeral port and lives as long as one read.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import urllib.parse
from typing import Any

from navig_sdk import ssrf
from navig_sdk.ssrf import SsrfBlockedError, SsrfPolicy, check_url

logger = logging.getLogger(__name__)

_HEAD_LIMIT = 64 * 1024
_CONNECT_TIMEOUT = 10.0
_CHUNK = 64 * 1024
_DROP_HEADERS = (b"proxy-connection", b"proxy-authorization", b"connection", b"keep-alive")


def checked_addresses(host: str, policy: SsrfPolicy) -> list[str]:
    """Resolve *host* once and return its addresses, or raise if the policy denies ANY of them."""
    addresses = list(dict.fromkeys(ssrf.resolve_host(host)))
    if not addresses:
        raise OSError(f"no address for {host}")
    if policy.allow_private_network or host in policy.allowed_domains:
        return addresses
    for address in addresses:
        literal = address.partition("%")[0]  # drop an IPv6 zone index
        bracketed = f"[{literal}]" if ipaddress.ip_address(literal).version == 6 else literal
        check_url(f"http://{bracketed}/", policy)
    return addresses


class EgressProxy:
    """``async with EgressProxy(policy) as proxy: launch(proxy=proxy.url)``."""

    def __init__(self, policy: SsrfPolicy) -> None:
        self.policy = policy
        self.denied = 0
        self.bytes_in = 0
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("egress proxy is not running")
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def __aenter__(self) -> EgressProxy:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=_HEAD_LIMIT)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        upstream: asyncio.StreamWriter | None = None
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            request, _, rest = head.partition(b"\r\n")
            method, target, version = request.decode("latin-1").split(" ", 2)
            tunnel = method == "CONNECT"
            parts = urllib.parse.urlsplit(f"//{target}" if tunnel else target)
            if not parts.hostname or (not tunnel and parts.scheme != "http"):
                raise ValueError("unsupported proxy request")
            port = parts.port or (443 if tunnel else 80)
            up_reader, upstream = await self._connect(parts.hostname, port)
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            else:
                path = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
                kept = [
                    line for line in rest.split(b"\r\n")
                    if line and line.partition(b":")[0].strip().lower() not in _DROP_HEADERS
                ]
                lines = [f"{method} {path} {version}".encode("latin-1"), *kept, b"Connection: close"]
                upstream.write(b"\r\n".join(lines) + b"\r\n\r\n")
                await upstream.drain()
            await self._relay(reader, writer, up_reader, upstream)
        except SsrfBlockedError:
            self.denied += 1
            logger.warning("browser egress blocked a connection to a private/internal address")
            await self._refuse(writer, b"403 Forbidden")
        except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError):
            await self._refuse(writer, b"502 Bad Gateway")
        finally:
            for stream in (upstream, writer):
                if stream is not None:
                    stream.close()

    async def _connect(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        addresses = await asyncio.to_thread(checked_addresses, host, self.policy)
        error: Exception = OSError("no address")
        for address in addresses:
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(address, port), _CONNECT_TIMEOUT
                )
            except (OSError, asyncio.TimeoutError) as exc:
                error = exc
        raise error

    async def _relay(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        up_writer: asyncio.StreamWriter,
    ) -> None:
        async def pump(
            source: asyncio.StreamReader, sink: asyncio.StreamWriter, count: bool
        ) -> None:
            try:
                while data := await source.read(_CHUNK):
                    if count:
                        self.bytes_in += len(data)
                    sink.write(data)
                    await sink.drain()
                if sink.can_write_eof():
                    sink.write_eof()
            except OSError:
                sink.close()

        up = asyncio.ensure_future(pump(reader, up_writer, False))
        try:
            await pump(up_reader, writer, True)
        finally:
            up.cancel()
            await asyncio.gather(up, return_exceptions=True)

    @staticmethod
    async def _refuse(writer: asyncio.StreamWriter, status: bytes) -> None:
        try:
            writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        except OSError:
            pass  # the browser already hung up
