"""One-shot, read-only JavaScript rendering in a supervised, isolated process.

For anonymous public pages whose text appears only after their scripts run. It returns a DOM
snapshot, never a picture: the engine runs with mock layout, so geometry means nothing.

The caller owns policy. It supplies the URL, a time budget and the address policy; this module
turns those into a fixed argv, runs the process without a shell, without inherited environment,
cookies or profile, and guarantees that the whole process tree is gone when it returns.

Isolation is required, not preferred. On Linux it is bubblewrap (own PID/IPC/mount namespaces, a
private /tmp, no home directory). Elsewhere ``MoliEngine`` refuses with ``isolation_unavailable``.
``unsafe_no_sandbox`` exists for this repository's tests and benchmark and is not reachable from
configuration.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

MAX_URL = 8192
MAX_STDERR = 64 * 1024

#: NAVIG denies these; Moli's ``--block-private-networks`` (v1.1.33) alone does not. Loopback,
#: RFC 1918, link-local, CGNAT, ULA and IPv4-mapped forms are already covered by that flag.
#: An IPv6 range that tunnels IPv4 is denied whole, which is stricter than NAVIG's unwrapping.
DENY_CIDRS = (
    "0.0.0.0/8", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "240.0.0.0/4",
    "64:ff9b::/96", "2002::/16", "2001::/32",
)

#: Failures that say something about the engine, not about the page. They feed a breaker.
ENGINE_FAULTS = frozenset({"crashed", "malformed", "memory"})


class LightEngineError(RuntimeError):
    """``code`` is one of: absent, untrusted, unsupported_version, isolation_unavailable, timeout,
    cancelled, oversized, memory, malformed, crashed, policy_denied, navigation_failed."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class LightRequest:
    url: str
    timeout_s: float
    navigate_s: float = 5.0
    settle_s: float = 3.0
    allow_private: bool = False
    max_bytes: int = 4 * 1024 * 1024
    max_rss: int = 768 * 1024 * 1024
    extra_deny: tuple[str, ...] = ()
    #: Give up on a loaded page that has shown no text of its own for this long. 0 waits out
    #: ``settle_s``; set it only when a stronger reader comes next.
    stuck_s: float = 0.0


@dataclass(frozen=True)
class LightSnapshot:
    html: str
    final_url: str
    status: int | None
    title: str
    engine: str
    elapsed_ms: float
    bytes_out: int
    peak_rss: int = 0
    cpu_s: float = 0.0
    #: The page still had a data request open, so its text may not be all of it.
    pending: bool = False


class LightEngine(Protocol):
    name: str

    def read(self, request: LightRequest, cancel: threading.Event) -> LightSnapshot: ...


# ── process supervision ──────────────────────────────────────────────────────


@dataclass
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    elapsed_ms: float
    peak_rss: int
    cpu_s: float


@dataclass
class _Meter:
    """Peak tree RSS and CPU, sampled; short-lived children between samples are missed."""

    pid: int
    peak: int = 0
    cpu: dict[int, float] = field(default_factory=dict)

    def sample(self) -> None:
        import psutil  # noqa: PLC0415

        total = 0
        try:
            root = psutil.Process(self.pid)
            for proc in (root, *root.children(recursive=True)):
                try:
                    total += proc.memory_info().rss
                    times = proc.cpu_times()
                    self.cpu[proc.pid] = times.user + times.system
                except psutil.Error:
                    continue
        except psutil.Error:
            return
        self.peak = max(self.peak, total)


_live: set[subprocess.Popen[bytes]] = set()
_live_lock = threading.Lock()


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill *proc* and every descendant. Only ever a tree this module started."""
    import psutil  # noqa: PLC0415

    victims: list[Any] = []
    if proc.poll() is None:  # a reaped pid may already belong to someone else
        try:
            victims = psutil.Process(proc.pid).children(recursive=True)
        except psutil.Error:
            pass
        proc.kill()
    for victim in victims:
        try:
            victim.kill()  # psutil refuses if the pid was recycled
        except psutil.Error:
            pass
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        pass


@atexit.register
def _kill_live() -> None:
    with _live_lock:
        procs = list(_live)
    for proc in procs:
        _kill_tree(proc)


def run_bounded(
    argv: Sequence[str],
    *,
    stdin: bytes,
    env: dict[str, str],
    cwd: str,
    timeout_s: float,
    max_stdout: int,
    max_rss: int,
    cancel: threading.Event,
) -> ProcessResult:
    """Run *argv* to completion inside hard limits, or raise with the whole tree dead."""
    started = time.monotonic()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            list(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, cwd=cwd, creationflags=flags, start_new_session=os.name == "posix",
        )
    except OSError as exc:
        raise LightEngineError("crashed", type(exc).__name__) from exc
    with _live_lock:
        _live.add(proc)

    out, err = bytearray(), bytearray()
    oversized = threading.Event()

    def drain(stream: Any, sink: bytearray, cap: int, fatal: bool) -> None:
        while chunk := stream.read1(65536):
            room = cap - len(sink)
            sink.extend(chunk[: max(room, 0)])
            if fatal and len(chunk) > room:
                oversized.set()
                return

    def feed() -> None:
        try:
            with proc.stdin as pipe:  # type: ignore[union-attr]
                pipe.write(stdin)
        except OSError:
            pass  # exited before reading: the exit code tells the story

    threads = [
        threading.Thread(target=drain, args=(proc.stdout, out, max_stdout, True), daemon=True),
        threading.Thread(target=drain, args=(proc.stderr, err, MAX_STDERR, False), daemon=True),
        threading.Thread(target=feed, daemon=True),
    ]
    for thread in threads:
        thread.start()

    meter = _Meter(proc.pid)
    try:
        while True:
            meter.sample()
            if cancel.is_set():
                raise LightEngineError("cancelled")
            if oversized.is_set():
                raise LightEngineError("oversized", f"more than {max_stdout} bytes")
            if meter.peak > max_rss:
                raise LightEngineError("memory", f"more than {max_rss} bytes resident")
            left = timeout_s - (time.monotonic() - started)
            if left <= 0:
                raise LightEngineError("timeout", f"{timeout_s:.1f}s")
            try:
                proc.wait(min(0.05, left))
                break
            except subprocess.TimeoutExpired:
                continue
        for thread in threads:
            thread.join(2)
        if oversized.is_set():
            raise LightEngineError("oversized", f"more than {max_stdout} bytes")
        return ProcessResult(
            proc.returncode, bytes(out), bytes(err), (time.monotonic() - started) * 1000,
            meter.peak, sum(meter.cpu.values()),
        )
    finally:
        _kill_tree(proc)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not any(t.is_alive() for t in threads):
                stream.close()
        with _live_lock:
            _live.discard(proc)


# ── isolation ────────────────────────────────────────────────────────────────


def bwrap_argv(bwrap: str, binary: str) -> list[str]:
    """Bubblewrap prefix: network shared, everything else private, no home, no secrets."""
    argv = [
        bwrap, "--unshare-all", "--share-net", "--die-with-parent", "--new-session", "--clearenv",
        "--cap-drop", "ALL", "--setenv", "HOME", "/tmp", "--setenv", "TMPDIR", "/tmp",  # noqa: S108
        "--ro-bind", "/usr", "/usr", "--proc", "/proc", "--dev", "/dev",
        "--size", str(256 * 1024 * 1024), "--tmpfs", "/tmp",  # noqa: S108
    ]
    for path in ("/lib", "/lib64", "/bin"):
        if os.path.islink(path):
            argv += ["--symlink", os.readlink(path), path]
        elif os.path.isdir(path):
            argv += ["--ro-bind", path, path]
    for path in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/ssl",
                 "/etc/ca-certificates", "/etc/pki"):
        if os.path.exists(path):
            argv += ["--ro-bind", os.path.realpath(path), path]
    return [*argv, "--ro-bind", binary, "/engine", "--chdir", "/tmp", "--", "/engine"]  # noqa: S108


def _trusted_binary(path: str) -> str:
    """An absolute path to a regular file that other users cannot rewrite."""
    if not path or not os.path.isabs(path) or not os.path.isfile(path):
        raise LightEngineError("absent")
    real = os.path.realpath(path)
    if os.name == "posix":
        for item in (real, os.path.dirname(real)):
            info = os.stat(item)
            if info.st_mode & stat.S_IWOTH or info.st_uid not in (0, os.geteuid()):
                raise LightEngineError("untrusted", "writable by another user")
    return real


# ── Moli ─────────────────────────────────────────────────────────────────────

# Runs before the page's own scripts and notes its open fetch and XHR calls. ``fetch`` answers when the
# headers arrive, so reading the body is noted too. An address asked for more than three times is a
# beacon or a poll and is left out.
_TRACK_JS = r"""(()=>{const s=window.__navigNet={open:new Map(),last:0,asked:{}};
const begin=u=>{const k=String(u&&u.url||u).split('?')[0],id={};
if((s.asked[k]=(s.asked[k]||0)+1)<=3)s.open.set(id,Date.now());return id};
const end=id=>{if(s.open.delete(id))s.last=Date.now()};
const f=window.fetch;if(f)window.fetch=function(...a){const id=begin(a[0]);
let p;try{p=f.apply(this,a)}catch(e){end(id);throw e}
p.then(()=>end(id),()=>end(id));return p};
if(window.Response)for(const k of ['text','json','blob','arrayBuffer','formData']){
const read=Response.prototype[k];if(read)Response.prototype[k]=function(){
const id=begin('body '+this.url),p=read.call(this);p.then(()=>end(id),()=>end(id));return p}}
const x=XMLHttpRequest.prototype,open=x.open,send=x.send;
x.open=function(m,u,...r){this.__navigUrl=u;return open.call(this,m,u,...r)};
x.send=function(...a){const id=begin(this.__navigUrl);
this.addEventListener('loadend',()=>end(id),{once:true});
try{return send.apply(this,a)}catch(e){end(id);throw e}}})()"""

_PENDING = ' data-navig-pending="1"'

# True once the page's own text is present, is not a loading marker, and has not changed for 250 ms;
# or once ``settle`` ms have passed, because the caller judges the snapshot anyway; or, if ``stuck``
# is given, once a fully loaded page has stayed empty or on its loading marker that long. Script and
# <noscript> source is removed first: matching it is how a reader mistakes a shell for a page.
# Where ``_TRACK_JS`` ran, still text counts only once data requests have been quiet for 250 ms too. One
# open for over 2 s is not waited for; the page is then marked as pending instead. There this check also
# shares the page's only thread: half a second without one means the page was frozen, and whatever
# arrived meanwhile has yet to be drawn. Its own script files are waited for in the same way as data: a
# server may send a first draft that they replace.
READY_JS = r"""((settle,stuck)=>{
const s=window.__navigRead||(window.__navigRead={t:Date.now(),n:-1,a:0}),now=Date.now();
const net=window.__navigNet,open=net?[...net.open.values()]:[];
const loading=net&&document.readyState!=='complete';
const done=()=>{if(open.length||loading)document.documentElement.setAttribute('data-navig-pending','1');return true};
if(now-s.t>=settle)return done();
if(document.readyState==='loading'||!document.body)return false;
const c=document.body.cloneNode(true);
c.querySelectorAll('script,style,noscript,template,nav,footer,aside,dialog,[role=dialog],'
+'[role=navigation],[class*=consent],[class*=cookie],[id*=consent],[id*=cookie]')
.forEach(e=>e.remove());
const t=(c.textContent||'').replace(/\s+/g,' ').trim();
if(t.length!==s.n||(net&&now-s.p>=500)){s.n=t.length;s.a=now}
s.p=now;
const bare=!t.length||(t.length<200&&/^(loading|please wait|one moment)/i.test(t));
return bare?stuck>0&&document.readyState==='complete'&&now-s.a>=stuck:now-s.a>=250&&(!net||(now-net.last>=250&&open.every(t=>now-t>=2000)&&(!loading||now-s.t>=2000)))&&done()})"""

# Sent on stdin, so the URL never appears in a process list. A blocked or dead navigation leaves
# the engine on about:blank with no error, so that phase has a deadline of its own.
_NAVIGATE_JS = """(()=>{if(!/^https?:$/.test(location.protocol)){
const g=window.__navigGo||(window.__navigGo={t:Date.now(),done:0});
if(!g.done){g.done=1;setTimeout(()=>{location.href=__URL__},0)}
return Date.now()-g.t>=__NAV__}
return __READY__(__SETTLE__,__STUCK__)})()"""

_BLOCKED = re.compile(rb"blocked (?:private network )?address", re.I)


class MoliEngine:
    """https://github.com/lexmount/moli (MIT OR Apache-2.0), driven through its ``fetch`` CLI."""

    name = "moli"
    #: Address policy, output shape and readiness were verified against exactly these.
    SUPPORTED = frozenset({"1.1.33"})

    def __init__(self, path: str, *, unsafe_no_sandbox: bool = False) -> None:
        self._path = path
        self._unsafe = unsafe_no_sandbox
        self._ready: tuple[str, float, list[str]] | None = None

    def _launcher(self, cancel: threading.Event) -> list[str]:
        """argv prefix for a verified binary; re-verified whenever the file changes."""
        binary = _trusted_binary(self._path)
        stamp = os.stat(binary).st_mtime
        if self._ready and self._ready[:2] == (binary, stamp):
            return self._ready[2]
        if self._unsafe:
            prefix = [binary]
        else:
            bwrap = shutil.which("bwrap") if sys.platform == "linux" else None
            if not bwrap:
                raise LightEngineError("isolation_unavailable", sys.platform)
            prefix = bwrap_argv(bwrap, binary)
        probe = self._run([*prefix, "--version"], b"", 10.0, 4096, 512 * 1024 * 1024, cancel)
        match = re.fullmatch(r"moli (\S+)", probe.stdout.decode("utf-8", "replace").strip())
        if probe.returncode != 0 and not self._unsafe and b"bwrap:" in probe.stderr:
            raise LightEngineError("isolation_unavailable", "bubblewrap could not start")
        if not match or match[1] not in self.SUPPORTED:
            raise LightEngineError("unsupported_version", match[1][:40] if match else "unknown")
        self._ready = (binary, stamp, prefix)
        return prefix

    @staticmethod
    def _run(
        argv: list[str], stdin: bytes, timeout_s: float, max_stdout: int, max_rss: int,
        cancel: threading.Event,
    ) -> ProcessResult:
        with tempfile.TemporaryDirectory(prefix="navig-read-", ignore_cleanup_errors=True) as job:
            env = {"HOME": job, "TMPDIR": job, "TEMP": job, "TMP": job}
            if os.name == "nt":
                env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")
            return run_bounded(
                argv, stdin=stdin, env=env, cwd=job, timeout_s=timeout_s, max_stdout=max_stdout,
                max_rss=max_rss, cancel=cancel,
            )

    def read(self, request: LightRequest, cancel: threading.Event) -> LightSnapshot:
        started = time.monotonic()
        if not re.match(r"https?://", request.url, re.I) or len(request.url) > MAX_URL:
            raise LightEngineError("navigation_failed", "unsupported url")
        prefix = self._launcher(cancel)
        budget = request.timeout_s - (time.monotonic() - started)
        if budget <= 0.5:
            raise LightEngineError("timeout", "no budget left")
        deny = [*DENY_CIDRS, *request.extra_deny] if not request.allow_private else [
            *request.extra_deny
        ]
        argv = [
            *prefix, "fetch", "--dump", "json", "--wait-script-file", "-",
            "--timeout-ms", str(int(max(budget - 0.5, 0.3) * 1000)),
            "--http-max-response-size", str(request.max_bytes), "--disable-subframes",
            "--block-host-file-access", "--document-start-script", _TRACK_JS,
        ]
        if not request.allow_private:
            argv.append("--block-private-networks")
        if deny:
            argv += ["--block-cidrs", ",".join(deny)]
        script = (
            _NAVIGATE_JS.replace("__READY__", READY_JS)
            .replace("__SETTLE__", str(int(request.settle_s * 1000)))
            .replace("__STUCK__", str(int(request.stuck_s * 1000)))
            .replace("__NAV__", str(int(min(request.navigate_s, budget) * 1000)))
            .replace("__URL__", json.dumps(request.url))
        )
        done = self._run(
            [*argv, "about:blank"], script.encode(), budget, request.max_bytes, request.max_rss,
            cancel,
        )
        if done.returncode != 0:
            if _BLOCKED.search(done.stderr):
                raise LightEngineError("policy_denied")
            if b"readiness timed out" in done.stderr:
                raise LightEngineError("timeout", "page never became ready")
            if b"failed to fetch" in done.stderr:
                raise LightEngineError("navigation_failed")
            raise LightEngineError("crashed", f"exit {done.returncode}")
        return self._parse(done, (time.monotonic() - started) * 1000)

    def _parse(self, done: ProcessResult, elapsed_ms: float) -> LightSnapshot:
        try:
            payload = json.loads(done.stdout)
            html, final_url, status = payload["html"], payload["final_url"], payload["status"]
            if not isinstance(final_url, str) or not isinstance(status, int):
                raise TypeError("metadata")
            if html is not None and not isinstance(html, str):
                raise TypeError("html")
        except (ValueError, KeyError, TypeError) as exc:
            raise LightEngineError("malformed", type(exc).__name__) from exc
        if html is None or not final_url.startswith(("http://", "https://")):
            raise LightEngineError("navigation_failed", "blocked, unreachable or not a document")
        pending = _PENDING in html
        return LightSnapshot(
            html=html.replace(_PENDING, "", 1), pending=pending, final_url=final_url, status=status, title=str(payload.get("title") or ""),
            engine=self.name, elapsed_ms=elapsed_ms, bytes_out=len(done.stdout),
            peak_rss=done.peak_rss, cpu_s=done.cpu_s,
        )


def default_engine(path: str) -> LightEngine:
    """The one production adapter. *path* comes from the operator's config, never from a model."""
    return MoliEngine(os.path.expanduser(path))
