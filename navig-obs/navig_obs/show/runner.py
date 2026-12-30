"""Run the show bridge as its own process, on the machine OBS runs on.

The bridge used to start only inside the navig gateway. Since the gateway moved
to the brain host (2026-10-24), the gateway cannot reach OBS — obs-websocket
stays on the workstation's loopback — so deploy toasts, event-feed character beats and
the tally page events stopped (the feed state froze at its last 2026-10-22
position). ``navig obs show run`` hosts the same :class:`ShowBridge` here.

It also serves, on this machine's loopback (port ``obs.show.moment_port``,
default 8790; 0 turns it off), the ``POST /obs/character/moment`` route the
character page beacons to — the recording markers ``navig obs clips`` cuts from.
That route lived only in the gateway, so from 2026-10-24 to 2026-12-17 no
moment was recorded anywhere. Beside it, ``GET /api/deck/obs/show`` answers
``{running, momentsReady}`` only — the probe a show's page installer uses to find the
route (it tries 8790 first); the bridge's full status stays behind the deck.

What it does NOT carry (gateway-only, unchanged): the store-sale ring (it rides
the gateway's notification bus).

One process per machine: a lock file refuses a second runner, so two bridges
never toast the same patch twice. A bridge inside a *local* gateway is not seen
by that lock — run one or the other.

A windowless process has no console, so a crash would leave no trace and nothing
would bring it back (the bridge died silently on 2026-12-03). Hence: every
uncaught error and native fault goes to the log file, an hourly heartbeat dates
the last sign of life, and the sign-in entry runs :func:`supervise`, which
restarts the bridge process when it exits.
"""

from __future__ import annotations

import asyncio
import faulthandler
import logging
import os
import subprocess
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable

from navig_obs.show.settings import ShowSettings, _cfg, state_dir

LOG_MAX_BYTES = 256 * 1024
HEARTBEAT_SECONDS = 3600
# The child's exit codes that mean "do not restart": a clean stop, the bridge
# switched off (2), or another bridge already holds this machine (3).
NO_RESTART_CODES = frozenset({0, 2, 3})
BACKOFF_START = 5.0
BACKOFF_MAX = 300.0
STABLE_SECONDS = 600.0
MOMENT_PORT = 8790  # the old local gateway port: page installers probe it first

log = logging.getLogger("navig_obs.show.runner")


def log_path() -> Path:
    return state_dir() / "show-run.log"


def lock_path() -> Path:
    return state_dir() / "show-run.lock"


class AlreadyRunning(RuntimeError):
    """Another `navig obs show run` holds the lock on this machine."""


class RunLock:
    """An exclusive, OS-held lock on a file: released by the OS when the process dies."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: Any = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")  # noqa: SIM115 — held for the process life
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise AlreadyRunning(f"another show bridge holds {self.path}") from exc
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        self._fh.close()
        self._fh = None


def attach_log_file(path: Path | None = None) -> logging.Handler:
    """The windowless runner has no console: bridge logs go to a small rotating file."""
    target = path or log_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(target, maxBytes=LOG_MAX_BYTES, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger = logging.getLogger("navig_obs")
    logger.addHandler(handler)
    if logger.level == logging.NOTSET or logger.level > logging.INFO:
        logger.setLevel(logging.INFO)
    return handler


def install_crash_logging(path: Path | None = None) -> None:
    """Send every uncaught error — main thread, other threads, native faults — to the log."""
    target = path or log_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fault_fh = open(target.with_suffix(".faults"), "a", encoding="utf-8")  # noqa: SIM115 — process life
    faulthandler.enable(file=fault_fh)

    def _main_hook(exc_type, exc, tb):  # type: ignore[no-untyped-def]
        log.critical("obs-show: crashed", exc_info=(exc_type, exc, tb))

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        log.critical("obs-show: thread %s crashed", getattr(args.thread, "name", "?"),
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))  # type: ignore[arg-type]

    sys.excepthook = _main_hook
    threading.excepthook = _thread_hook


def _loop_exception_handler(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    exc = context.get("exception")
    log.error("obs-show: %s", context.get("message", "async error"),
              exc_info=(type(exc), exc, exc.__traceback__) if exc else None)


async def _heartbeat(every: float) -> None:
    while True:
        await asyncio.sleep(every)
        log.info("obs-show: alive")


def moment_port() -> int:
    """Loopback port for the moment route (``NAVIG_OBS_MOMENT_PORT`` > config > 8790; 0 = off)."""
    raw = os.environ.get("NAVIG_OBS_MOMENT_PORT") or _cfg("obs.show.moment_port")
    try:
        port = int(raw) if raw not in (None, "") else MOMENT_PORT
    except ValueError:
        return MOMENT_PORT
    return port if 0 <= port <= 65535 else MOMENT_PORT


async def serve_moments(bridge: Any, port: int, host: str = "127.0.0.1") -> Any:
    """Serve the character page's moment beacon next to the bridge → the aiohttp runner."""
    from aiohttp import web

    from navig_obs.plugin import mount_moment_routes

    async def probe(_request: Any) -> Any:
        status = bridge.status() if hasattr(bridge, "status") else {}
        return web.json_response({"running": True, "momentsReady": bool(status.get("momentsReady"))})

    app = web.Application(client_max_size=8192)
    mount_moment_routes(app, lambda: bridge)
    app.router.add_get("/api/deck/obs/show", probe)
    site_runner = web.AppRunner(app, access_log=None)
    await site_runner.setup()
    try:
        await web.TCPSite(site_runner, host, port).start()
    except BaseException:
        await site_runner.cleanup()
        raise
    return site_runner


async def run_bridge(
    settings: ShowSettings,
    *,
    bridge_factory: Callable[[ShowSettings], Any] | None = None,
    stop: asyncio.Event | None = None,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
    port: int | None = None,
) -> None:
    """Start the bridge (and its moment route), hold until ``stop`` is set (or the task
    is cancelled), stop both. A busy port costs the route, never the bridge."""
    if bridge_factory is None:
        from navig_obs.show.bridge import ShowBridge

        bridge_factory = ShowBridge
    asyncio.get_running_loop().set_exception_handler(_loop_exception_handler)
    bridge = bridge_factory(settings)
    done = stop or asyncio.Event()
    await bridge.start()
    served = None
    listen = moment_port() if port is None else port
    if listen:
        try:
            served = await serve_moments(bridge, listen)
            log.info("obs-show: moment route on 127.0.0.1:%s", listen)
        except OSError as exc:
            log.warning("obs-show: moment route NOT served — port %s busy (%s); "
                        "set obs.show.moment_port", listen, exc)
    beat = asyncio.create_task(_heartbeat(heartbeat_seconds))
    try:
        await done.wait()
    finally:
        beat.cancel()
        if served is not None:
            await served.cleanup()
        await bridge.stop()


def supervise(
    argv: list[str],
    *,
    spawn: Callable[[list[str]], int] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    max_restarts: int | None = None,
) -> int:
    """Run the bridge as a child process and start it again whenever it exits.

    Stops on the codes in :data:`NO_RESTART_CODES`. Backs off 5 s → 300 s
    between restarts, and resets the backoff once a child has stayed up
    :data:`STABLE_SECONDS`. Returns the last exit code.
    """
    run = spawn or (lambda a: subprocess.call(a, stdin=subprocess.DEVNULL,  # noqa: S603 — our own interpreter
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    backoff = BACKOFF_START
    restarts = 0
    while True:
        started = clock()
        code = run(argv)
        if code in NO_RESTART_CODES:
            log.info("obs-show: bridge exited (%s) — supervisor stops", code)
            return code
        if clock() - started >= STABLE_SECONDS:
            backoff = BACKOFF_START
        if max_restarts is not None and restarts >= max_restarts:
            return code
        restarts += 1
        log.warning("obs-show: bridge exited (%s) — restarting in %ss", code, int(backoff))
        sleep(backoff)
        backoff = min(backoff * 2, BACKOFF_MAX)
