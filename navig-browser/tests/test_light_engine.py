"""The light engine's process boundary, with a scripted engine; plus the real binary when given.

Set ``NAVIG_TEST_MOLI`` to a Moli 1.1.33 executable to run the real-binary tests. They are skipped
visibly otherwise: nothing here downloads one.
"""

from __future__ import annotations

import http.server
import json
import os
import sys
import threading
import time

import psutil
import pytest
from navig_browser import light_engine
from navig_browser.light_engine import (
    DENY_CIDRS,
    LightEngineError,
    LightRequest,
    MoliEngine,
    ProcessResult,
    bwrap_argv,
    run_bounded,
)


def _run(code: str, **over):
    args = dict(stdin=b"", env=dict(os.environ), cwd=os.getcwd(), timeout_s=20.0, max_stdout=100_000,
                max_rss=2 * 1024**3, cancel=threading.Event())
    return run_bounded([sys.executable, "-c", code], **{**args, **over})


def _gone(pid: int) -> bool:
    for _ in range(60):
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return False


# A parent that starts a child which would outlive it, then records both pids.
_FAMILY = """
import subprocess, sys, os, time
kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
open({path!r}, "w").write(f"{{os.getpid()}} {{kid.pid}}")
{then}
"""


@pytest.mark.parametrize(
    ("then", "over", "code"),
    [
        ("time.sleep(120)", {"timeout_s": 3.0}, "timeout"),
        ("sys.stdout.write('x' * 5_000_000); time.sleep(120)", {}, "oversized"),
        ("x = bytearray(300_000_000); time.sleep(120)", {"max_rss": 150_000_000}, "memory"),
    ],
)
def test_limits_kill_the_whole_tree(tmp_path, then, over, code):
    pids = tmp_path / "pids"
    with pytest.raises(LightEngineError) as error:
        _run(_FAMILY.format(path=str(pids), then=then), **over)
    assert error.value.code == code
    assert all(_gone(int(pid)) for pid in pids.read_text().split())
    assert not light_engine._live


def test_cancel_kills_the_whole_tree_promptly(tmp_path):
    pids, cancel = tmp_path / "pids", threading.Event()

    def later() -> None:
        while not (pids.exists() and pids.read_text().count(" ")):
            time.sleep(0.02)
        cancel.set()

    threading.Thread(target=later, daemon=True).start()
    started = time.monotonic()
    with pytest.raises(LightEngineError, match="cancelled"):
        _run(_FAMILY.format(path=str(pids), then="time.sleep(120)"), cancel=cancel)
    assert time.monotonic() - started < 15
    assert all(_gone(int(pid)) for pid in pids.read_text().split())


def test_a_stderr_flood_is_bounded_and_does_not_block():
    done = _run("import sys; sys.stderr.write('e' * 3_000_000); print('ok')")
    assert done.returncode == 0 and done.stdout.strip() == b"ok"
    assert len(done.stderr) == light_engine.MAX_STDERR


# ── the Moli adapter, driven through a scripted stand-in ─────────────────────

_FAKE = """
import json, os, sys
script = sys.stdin.read()
behaviour = os.path.basename(__file__)[:-3]
if behaviour == "crash": sys.exit(139)
if behaviour == "blocked": sys.exit("moli: error: blocked private network address 10.0.0.1")
if behaviour == "garbage": print("{not json"); sys.exit(0)
if behaviour == "badtypes": print(json.dumps({"html": 3, "final_url": "http://a/", "status": 200})); sys.exit(0)
if behaviour == "blank": print(json.dumps({"html": "<p>", "final_url": "about:blank", "status": 200})); sys.exit(0)
seen = {"argv": sys.argv, "env": dict(os.environ), "cwd": os.getcwd(), "script": script}
print(json.dumps({"html": json.dumps(seen), "final_url": "http://a.test/end", "status": 200, "title": "T"}))
"""


def _engine(tmp_path, monkeypatch, behaviour: str) -> MoliEngine:
    script = tmp_path / f"{behaviour}.py"
    script.write_text(_FAKE)
    monkeypatch.setattr(
        MoliEngine, "_launcher", lambda self, cancel: [sys.executable, str(script)]
    )
    return MoliEngine("unused")


def test_the_child_sees_no_secrets_and_the_url_is_not_in_argv(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_SECRET_FOR_TEST", "s3cret")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pw@proxy:1")
    url = 'http://a.test/x?token=abc"</script>'
    shot = _engine(tmp_path, monkeypatch, "fine").read(LightRequest(url, 20), threading.Event())
    seen = json.loads(shot.html)
    assert shot.final_url == "http://a.test/end" and shot.status == 200 and shot.title == "T"
    assert not {"NAVIG_SECRET_FOR_TEST", "HTTPS_PROXY", "PATH", "USERPROFILE"} & set(seen["env"])
    assert "a.test" not in " ".join(seen["argv"])
    assert json.dumps(url) in seen["script"]
    assert "--block-private-networks" in seen["argv"] and "--disable-subframes" in seen["argv"]
    assert seen["argv"][seen["argv"].index("--block-cidrs") + 1] == ",".join(DENY_CIDRS)
    assert not os.path.exists(seen["cwd"]), "the job directory must not outlive the job"


def test_private_access_is_opened_only_when_the_policy_says_so(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch, "fine")
    seen = json.loads(engine.read(LightRequest("http://a/", 20, allow_private=True),
                                  threading.Event()).html)
    assert "--block-private-networks" not in seen["argv"]


@pytest.mark.parametrize(
    ("behaviour", "code"),
    [("crash", "crashed"), ("blocked", "policy_denied"), ("garbage", "malformed"),
     ("badtypes", "malformed"), ("blank", "navigation_failed")],
)
def test_failures_are_told_apart(tmp_path, monkeypatch, behaviour, code):
    engine = _engine(tmp_path, monkeypatch, behaviour)
    with pytest.raises(LightEngineError) as error:
        engine.read(LightRequest("http://a.test/", 20), threading.Event())
    assert error.value.code == code


@pytest.mark.parametrize("url", ["file:///etc/passwd", "javascript:alert(1)", "http://a/" + "x" * 9000])
def test_only_bounded_http_urls_reach_the_engine(tmp_path, monkeypatch, url):
    with pytest.raises(LightEngineError, match="navigation_failed"):
        _engine(tmp_path, monkeypatch, "fine").read(LightRequest(url, 20), threading.Event())


# ── what may run at all ──────────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["", "moli", "/no/such/moli"])
def test_a_missing_or_relative_binary_is_absent(path):
    with pytest.raises(LightEngineError, match="absent"):
        MoliEngine(path)._launcher(threading.Event())


def _version(monkeypatch, text: str, code: int = 0) -> None:
    monkeypatch.setattr(MoliEngine, "_run", staticmethod(
        lambda *a, **k: ProcessResult(code, text.encode(), b"", 1.0, 0, 0.0)))


def test_an_unverified_version_is_refused(monkeypatch):
    _version(monkeypatch, "moli 1.2.0")
    with pytest.raises(LightEngineError, match="unsupported_version"):
        MoliEngine(sys.executable, unsafe_no_sandbox=True)._launcher(threading.Event())


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_without_isolation_the_engine_refuses(monkeypatch, platform):
    _version(monkeypatch, "moli 1.1.33")
    monkeypatch.setattr(light_engine.sys, "platform", platform)
    monkeypatch.setattr(light_engine.shutil, "which", lambda _name: None)
    monkeypatch.setattr(light_engine, "_trusted_binary", lambda path: path)
    with pytest.raises(LightEngineError, match="isolation_unavailable"):
        MoliEngine(sys.executable)._launcher(threading.Event())


def test_configuration_cannot_turn_isolation_off():
    assert light_engine.default_engine("/opt/moli")._unsafe is False


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership and mode bits")
def test_a_world_writable_binary_is_untrusted(tmp_path):
    binary = tmp_path / "moli"
    binary.write_text("")
    binary.chmod(0o777)
    with pytest.raises(LightEngineError, match="untrusted"):
        MoliEngine(str(binary))._launcher(threading.Event())


def test_the_sandbox_exposes_no_home_and_no_host_tmp():
    argv = bwrap_argv("/usr/bin/bwrap", "/opt/moli")
    assert {"--unshare-all", "--die-with-parent", "--clearenv", "--new-session"} <= set(argv)
    sources = [argv[i + 1] for i, item in enumerate(argv) if item in ("--ro-bind", "--bind")]
    assert "--bind" not in argv
    assert not [s for s in sources if s == "/" or s.startswith(("/home", "/root", "/var", "/tmp"))]


# ── the real binary ──────────────────────────────────────────────────────────

_MOLI = os.environ.get("NAVIG_TEST_MOLI", "")
real = pytest.mark.skipif(not _MOLI, reason="NAVIG_TEST_MOLI does not name a Moli 1.1.33 binary")


def _console(script: bytes) -> bytes:
    """A banner that holds still at once, and data that may come later."""
    return (b"<div id=root><p>Welcome to the console</p></div><script>"
            b"function add(t){root.innerHTML+='<p>'+t+'</p>'}" + script + b"</script>")


@pytest.fixture
def site(browsable_server):
    pages = {
        "/js": b"<title>Js</title><div id=root></div><script>setTimeout(()=>{"
               b"root.innerHTML='<p>rendered value 731</p>'},300)</script>",
        "/late": b"<div id=root>Loading...</div><script>setTimeout(()=>{"
                 b"root.innerHTML='<p>late value 912</p>'},1500)</script>",
        "/data": _console(b"fetch('/slow').then(r=>r.text()).then(add)"),
        "/xhr": _console(b"var x=new XMLHttpRequest();x.open('GET','/slow');"
                         b"x.onload=()=>add(x.responseText);x.send()"),
        "/frozen": _console(b"fetch('/soon').then(r=>r.text()).then(t=>setTimeout(()=>add(t),150));"
                            b"setTimeout(()=>{const z=Date.now();while(Date.now()-z<2300);},50)"),
        "/stream": _console(b"fetch('/body').then(r=>r.text()).then(add)"),
        "/draft": _console(b"") + b"<script src=/app.js defer></script>",
        "/app.js": b"add('data value 208')",
        "/poll": _console(b"fetch('/never')"),
        "/beacon": _console(b"setInterval(()=>fetch('/js?'+Date.now()),100)"),
        "/slow": b"data value 208",
        "/soon": b"data value 209",
        "/body": b"data value 208",
        "/never": b"late",
        "/hang": b"<p>x</p><script>while(true){}</script>",
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = pages.get(self.path.partition("?")[0], b"")
            time.sleep({"/slow": 1.2, "/app.js": 1.2, "/soon": 0.3, "/never": 60}.get(self.path, 0))
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            try:
                self.end_headers()
                self.wfile.flush()
                time.sleep(1.2 if self.path == "/body" else 0)  # headers first, body later
                self.wfile.write(body)
            except OSError:
                pass  # the engine was done and hung up

        def log_message(self, *_args):
            pass

    server = browsable_server(Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def _real() -> MoliEngine:
    return MoliEngine(_MOLI, unsafe_no_sandbox=sys.platform != "linux")


@real
def test_real_engine_reads_rendered_text(site):
    shot = _real().read(LightRequest(site + "/js", 20, allow_private=True), threading.Event())
    assert "rendered value 731" in shot.html and shot.final_url == site + "/js"
    assert shot.status == 200 and shot.peak_rss > 0


@real
def test_real_engine_gives_up_early_only_when_asked(site):
    """The page fills in after 1.5 s: a caller with a stronger reader need not wait for it."""
    url, took = site + "/late", {}
    for stuck in (0.0, 0.5):
        started = time.monotonic()
        shot = _real().read(LightRequest(url, 20, allow_private=True, stuck_s=stuck),
                            threading.Event())
        took[stuck] = time.monotonic() - started
        assert ('root"><p>late' in shot.html) is (stuck == 0.0)
    assert took[0.5] < took[0.0] - 0.5


@real
@pytest.mark.parametrize("path", ["/data", "/xhr", "/stream", "/draft"])
def test_real_engine_waits_for_data_after_a_banner(site, path):
    shot = _real().read(LightRequest(site + path, 20, allow_private=True), threading.Event())
    assert "data value 208" in shot.html and not shot.pending
    assert "data-navig-pending" not in shot.html


@real
def test_real_engine_lets_the_page_draw_a_slow_answer(site):
    """The page is frozen for over 2 s while its data arrives, and draws it 150 ms after that."""
    shot = _real().read(LightRequest(site + "/frozen", 40, allow_private=True, settle_s=20),
                        threading.Event())
    assert "data value 209" in shot.html and not shot.pending


@real
def test_real_engine_reports_a_request_it_did_not_wait_for(site):
    shot = _real().read(LightRequest(site + "/poll", 40, allow_private=True, settle_s=30),
                        threading.Event())
    assert "Welcome" in shot.html and shot.pending and "data-navig-pending" not in shot.html


@real
def test_real_engine_ignores_a_beacon(site):
    shot = _real().read(LightRequest(site + "/beacon", 40, allow_private=True, settle_s=30),
                        threading.Event())
    assert "Welcome" in shot.html and not shot.pending and shot.elapsed_ms < 25_000


@real
def test_real_engine_refuses_a_private_address(site):
    with pytest.raises(LightEngineError, match="navigation_failed|policy_denied"):
        _real().read(LightRequest(site + "/js", 20, navigate_s=2), threading.Event())


@real
def test_real_engine_hang_leaves_no_process(site):
    before = {p.pid for p in psutil.process_iter()}
    with pytest.raises(LightEngineError, match="timeout"):
        _real().read(LightRequest(site + "/hang", 6, allow_private=True), threading.Event())
    time.sleep(0.5)
    left = [p.info for p in psutil.process_iter(["pid", "name"])
            if p.info["pid"] not in before and p.info["name"] in ("moli", "moli.exe", "engine", "bwrap")]
    assert not left
