"""Import THIS tree's packages first.

navig-browser, navig-sdk, navig-vault, navig-media-core and navig are installed from the MAIN
checkout (or PyPI), so in a worktree the tests would import those rather than the code under
test.
"""

from __future__ import annotations

import http.server
import sys
from pathlib import Path

import pytest

_PLUGIN = Path(__file__).resolve().parents[1]
_REPO = _PLUGIN.parents[1]

for _dep in (
    _REPO / "registry" / "sdk" / "python" / "navig_sdk",
    _REPO / "plugins" / "navig-vault" / "navig_vault",
    _REPO / "plugins" / "navig-media-core" / "navig_media_core",
    _REPO / "core" / "navig",
):
    if (_dep / "__init__.py").exists():
        sys.path.insert(0, str(_dep.parent))
sys.path.insert(0, str(_PLUGIN))

# Ports Chromium refuses to open (net/base/port_util.cc, those above 1023). The OS can hand
# any of them to a server bound on port 0, and the page load then fails with
# net::ERR_UNSAFE_PORT: a random red that says nothing about the code under test.
CHROMIUM_BLOCKED_PORTS = frozenset(
    {1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080}
)


def bind_browsable_server(handler, server_class=http.server.ThreadingHTTPServer):
    """A loopback server on a free port that Chromium will open."""
    refused = []
    try:
        while True:
            server = server_class(("127.0.0.1", 0), handler)
            if server.server_address[1] not in CHROMIUM_BLOCKED_PORTS:
                return server
            refused.append(server)  # held until the end, so the OS cannot offer it again
    finally:
        for server in refused:
            server.server_close()


@pytest.fixture(scope="session")
def browsable_server():
    return bind_browsable_server
