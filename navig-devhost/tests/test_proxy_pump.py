"""The relay's idle poll must bound READS only — a slow reader is not a dead connection."""

from __future__ import annotations

import socket
import threading
import time

from navig_devhost.engine import proxy


def test_a_peer_that_pauses_reading_longer_than_the_poll_gets_every_byte(monkeypatch):
    # A short poll: the old recv timeout was set on the whole socket, so the other
    # pump's sendall() to it timed out after one poll and tore the relay down.
    monkeypatch.setattr(proxy, "_PUMP_POLL", 0.2)
    client, relay_a = socket.socketpair()
    relay_b, server = socket.socketpair()
    payload = b"x" * (8 << 20)  # far past the socket buffers, so sendall must block

    piper = threading.Thread(target=proxy._pipe, args=(relay_a, relay_b), daemon=True)
    piper.start()

    def write() -> None:
        try:
            client.sendall(payload)
            client.shutdown(socket.SHUT_WR)
        except OSError:
            pass  # the relay hung up on us — the assertion below reports it

    writer = threading.Thread(target=write, daemon=True)
    writer.start()

    time.sleep(1.0)  # the reader stalls for five polls
    got = 0
    server.settimeout(10)
    while chunk := server.recv(1 << 16):
        got += len(chunk)
    server.shutdown(socket.SHUT_WR)  # end the other direction so _pipe can finish
    piper.join(10)
    writer.join(10)
    client.close()
    server.close()
    assert got == len(payload)
    assert not piper.is_alive()
