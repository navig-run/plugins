"""With no dev server behind it, the relay must deliver its explanation, not a reset."""

from __future__ import annotations

import socket
import threading

import pytest
from navig_devhost.engine import proxy

SITE = proxy.Site("app.test", "127.0.0.2", 443, "127.0.0.1", 3645, "", "")


def _tcp_pair() -> tuple[socket.socket, socket.socket]:
    """Real TCP: only there does closing with unread bytes reset the peer."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        client = socket.create_connection(listener.getsockname(), timeout=10)
        return client, listener.accept()[0]


def _refuse(relay: socket.socket) -> None:
    proxy._send_502(relay, SITE)
    proxy._safe_close(relay)


@pytest.mark.parametrize("body", [b"", b"x" * 200_000], ids=["get", "post-with-a-body"])
def test_the_browser_reads_the_whole_page(body: bytes) -> None:
    client, relay = _tcp_pair()
    client.sendall(b"POST / HTTP/1.1\r\nHost: app.test\r\n\r\n")
    worker = threading.Thread(target=_refuse, args=(relay,), daemon=True)
    worker.start()
    client.sendall(body)
    client.shutdown(socket.SHUT_WR)
    worker.join(10)  # read only once the relay has closed: a reset would have dropped the page
    page = b""
    while chunk := client.recv(65536):
        page += chunk
    client.close()
    assert page.startswith(b"HTTP/1.1 502 ")
    assert b"dev server not reachable at 127.0.0.1:3645" in page
    assert not worker.is_alive()


def test_a_connection_that_sends_nothing_is_let_go(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proxy, "_REFUSE_WAIT", 0.2)
    client, relay = _tcp_pair()
    worker = threading.Thread(target=_refuse, args=(relay,), daemon=True)
    worker.start()
    worker.join(5)
    client.close()
    assert not worker.is_alive()
