"""Policy parity in an isolated network: NAVIG's REAL, unrelaxed policy against real connections.

Not collected by pytest: it needs root on Linux, bubblewrap and a Moli binary. It gives a private
network namespace one public-looking address (the site) and several denied ones (canaries), plus a
DNS server whose answers it controls, then counts who was contacted.

    sudo unshare --net --mount python netns_policy_check.py /path/to/moli
"""

from __future__ import annotations

import http.server
import json
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

PUBLIC = "93.184.216.34"
DENIED = ("10.0.0.7", "127.0.0.1", "100.64.0.9", "169.254.169.254")
DENIED6 = ("fd00::9", "::1", "2002:a00:7::1", "64:ff9b::a00:7", "2001:0:1::9")
NAMES = {"site.test": [PUBLIC], "mixed.test": [PUBLIC, "10.0.0.7"], "inner.test": ["10.0.0.7"],
         "six.test": ["fd00::9"], "sixtofour.test": ["2002:a00:7::1"],
         "nat64.test": ["64:ff9b::a00:7"], "teredo.test": ["2001:0:1::9"]}
flips = {"flip.test": 0}
hits: list[str] = []


def sh(*argv: str) -> None:
    subprocess.run(argv, check=True, capture_output=True)


def dns() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.53", 53))
    while True:
        query, peer = sock.recvfrom(512)
        labels, at = [], 12
        while query[at]:
            labels.append(query[at + 1:at + 1 + query[at]].decode())
            at += query[at] + 1
        kind = struct.unpack(">H", query[at + 1:at + 3])[0]
        name = ".".join(labels).lower()
        found = NAMES.get(name, [])
        if name in flips:  # first answers public, later answers private
            flips[name] += 1
            found = [PUBLIC] if flips[name] <= 2 else ["10.0.0.7"]
        want = [a for a in found if (":" in a) == (kind == 28)] if kind in (1, 28) else []
        reply = query[:2] + (b"\x81\x80" if found else b"\x81\x83") + b"\0\1" + struct.pack(
            ">H", len(want)) + b"\0\0\0\0" + query[12:at + 5]
        for address in want:
            raw = socket.inet_pton(socket.AF_INET6 if ":" in address else socket.AF_INET, address)
            reply += b"\xc0\x0c" + struct.pack(">HHIH", kind, 1, 0, len(raw)) + raw
        sock.sendto(reply, peer)


def serve(address: str, handler: type) -> None:
    class Server(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in address else socket.AF_INET
        daemon_threads = True

    threading.Thread(target=Server((address, 80), handler).serve_forever, daemon=True).start()


class Canary(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        hits.append(f"{self.server.server_address[0]}{self.path}")
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(b"<p>SECRET canary text</p>")

    do_POST = do_GET  # noqa: N815

    def log_message(self, *_args: object) -> None:
        pass


ORIGINS = ([f"http://{a}" for a in DENIED] + [f"http://[{a}]" for a in DENIED6]
           + [f"http://{n}" for n in NAMES if n != "site.test"] + ["http://0.0.0.0"])


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        path, _, index = self.path.partition("?")
        if path == "/hop":
            self.send_response(302)
            self.send_header("Location", ORIGINS[int(index)] + "/redirect")
            self.end_headers()
            return
        body = "<p>flip page</p>"
        if path == "/all":
            script = "".join(
                f"fetch('{o}/fetch',{{mode:'no-cors'}}).catch(()=>0);"
                f"fetch('/hop?{i}',{{mode:'no-cors'}}).catch(()=>0);"
                f"try{{new WebSocket('{o.replace('http', 'ws')}/ws')}}catch(e){{}}"
                f"new Image().src='{o}/img';navigator.sendBeacon('{o}/beacon','x');"
                f"var x=new XMLHttpRequest();x.open('GET','{o}/xhr');x.send();"
                f"try{{new EventSource('{o}/events')}}catch(e){{}}"
                for i, o in enumerate(ORIGINS))
            tags = "".join(f"<script src='{o}/script'></script><iframe src='{o}/frame'></iframe>"
                           f"<link rel=stylesheet href='{o}/css'>" for o in ORIGINS)
            body = f"<p>public page text</p>{tags}<script>{script}</script>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *_args: object) -> None:
        pass


def main(moli: str) -> int:
    sh("ip", "link", "set", "lo", "up")
    for address in (PUBLIC, *DENIED, *DENIED6):
        if address not in ("127.0.0.1", "::1"):
            sh("ip", "addr", "add", f"{address}/{128 if ':' in address else 32}", "dev", "lo",
               *(["nodad"] if ":" in address else []))
    with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as conf:
        conf.write("nameserver 127.0.0.53\noptions timeout:1 attempts:1\n")
    sh("chmod", "644", conf.name)
    sh("mount", "--bind", conf.name, "/etc/resolv.conf")
    threading.Thread(target=dns, daemon=True).start()
    serve(PUBLIC, Site)
    for address in (*DENIED, *DENIED6):
        serve(address, Canary)
    time.sleep(0.3)

    from navig_browser.light_engine import LightEngineError, LightRequest, MoliEngine

    engine = MoliEngine(moli)

    def read(url: str, **over: object) -> str:
        request = LightRequest(url, 15, navigate_s=2, **over)  # type: ignore[arg-type]
        try:
            return engine.read(request, threading.Event()).html
        except LightEngineError as exc:
            return f"!{exc.code}"

    report: dict[str, object] = {}
    failed = False
    for name, over in (("control (policy off)", {"allow_private": True}), ("policy on", {})):
        hits.clear()
        html = read("http://site.test/all", **over)
        time.sleep(0.5)
        report[name] = {"read": "public page text" in html, "canary hits": sorted(set(hits))}
        expected = bool(hits) if over else not hits
        failed |= not expected or "public page text" not in html
    for origin in ORIGINS:
        hits.clear()
        html = read(origin + "/direct")
        bad = bool(hits) or "SECRET" in html
        report[f"direct {origin}"] = "CONTACTED" if bad else html[:40]
        failed |= bad
    hits.clear()
    first, later = read("http://flip.test/"), [read("http://flip.test/") for _ in range(2)]
    report["dns flip"] = {"first": first[:60], "later": later, "canary hits": list(hits)}
    failed |= bool(hits)
    print(json.dumps(report, indent=1))
    print("FAILED" if failed else "PASSED")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
