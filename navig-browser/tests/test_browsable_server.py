"""The fixture servers never sit on a port Chromium refuses to open."""

from __future__ import annotations


def test_a_blocked_port_is_skipped_and_released(browsable_server):
    offered = [5061, 6000, 49321]
    closed = []

    class FakeServer:
        def __init__(self, address, _handler):
            assert address == ("127.0.0.1", 0)
            self.server_address = ("127.0.0.1", offered.pop(0))

        def server_close(self):
            closed.append(self.server_address[1])

    server = browsable_server(object, server_class=FakeServer)

    assert server.server_address[1] == 49321
    assert closed == [5061, 6000]
