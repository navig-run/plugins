"""`navig obs show run` — the bridge as its own process beside OBS."""

from __future__ import annotations

import asyncio
import logging

import pytest

from navig_obs.commands.air import autostart_command
from navig_obs.show import runner
from navig_obs.show.settings import ShowSettings


class FakeBridge:
    def __init__(self, settings):
        self.settings = settings
        self.events: list[str] = []

    async def start(self):
        self.events.append("start")

    async def stop(self):
        self.events.append("stop")


def test_run_bridge_starts_holds_and_stops():
    made: list[FakeBridge] = []

    def factory(s):
        made.append(FakeBridge(s))
        return made[-1]

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run_bridge(ShowSettings(enabled=True), bridge_factory=factory, stop=stop))
        await asyncio.sleep(0)
        assert made[0].events == ["start"]
        stop.set()
        await task

    asyncio.run(scenario())
    assert made[0].events == ["start", "stop"]


def test_run_bridge_stops_the_bridge_when_cancelled():
    made: list[FakeBridge] = []

    def factory(s):
        made.append(FakeBridge(s))
        return made[-1]

    async def scenario():
        task = asyncio.create_task(runner.run_bridge(ShowSettings(enabled=True), bridge_factory=factory))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert made[0].events == ["start", "stop"]


def test_second_runner_is_refused_then_allowed_after_release(tmp_path):
    first = runner.RunLock(tmp_path / "show-run.lock")
    first.acquire()
    second = runner.RunLock(tmp_path / "show-run.lock")
    with pytest.raises(runner.AlreadyRunning):
        second.acquire()
    first.release()
    second.acquire()
    second.release()


def test_log_file_receives_bridge_lines(tmp_path):
    handler = runner.attach_log_file(tmp_path / "show-run.log")
    try:
        logging.getLogger("navig_obs.show.bridge").info("obs-show: on (test)")
        handler.flush()
        assert "obs-show: on (test)" in (tmp_path / "show-run.log").read_text(encoding="utf-8")
    finally:
        logging.getLogger("navig_obs").removeHandler(handler)
        handler.close()


def test_autostart_command_names_the_verb(tmp_path):
    exe = tmp_path / "python.exe"
    exe.write_text("")
    assert autostart_command(str(exe), "show run") == f'"{exe}" -m navig obs show run'
    assert autostart_command(str(exe)) == f'"{exe}" -m navig obs air watch'


def test_cli_run_refuses_when_disabled(monkeypatch):
    from typer.testing import CliRunner

    from navig_obs.commands.show import show_app

    monkeypatch.setenv("NAVIG_OBS_SHOW_ENABLED", "false")
    result = CliRunner().invoke(show_app, ["run"])
    assert result.exit_code == 2
    assert "obs.show.enabled is off" in result.output


def test_supervisor_restarts_a_crashed_bridge_with_backoff():
    codes = iter([1, 1, 0])
    slept: list[float] = []
    calls: list[list[str]] = []

    def spawn(argv):
        calls.append(argv)
        return next(codes)

    rc = runner.supervise(["bridge"], spawn=spawn, sleep=slept.append, clock=lambda: 0.0)
    assert rc == 0
    assert len(calls) == 3
    assert slept == [runner.BACKOFF_START, runner.BACKOFF_START * 2]


@pytest.mark.parametrize("code", [2, 3])
def test_supervisor_stops_when_disabled_or_another_bridge_holds_the_machine(code):
    calls: list[list[str]] = []
    rc = runner.supervise(["bridge"], spawn=lambda a: calls.append(a) or code, sleep=lambda s: None)
    assert rc == code
    assert len(calls) == 1


def test_supervisor_resets_backoff_after_a_stable_run():
    codes = iter([1, 1, 1, 0])
    times = iter([0.0, 1.0, 10.0, 11.0, 100.0, 100.0 + runner.STABLE_SECONDS, 0.0, 0.0])
    slept: list[float] = []
    runner.supervise(["bridge"], spawn=lambda a: next(codes), sleep=slept.append, clock=lambda: next(times))
    assert slept == [runner.BACKOFF_START, runner.BACKOFF_START * 2, runner.BACKOFF_START]


def test_supervisor_logs_each_restart(caplog):
    caplog.set_level(logging.INFO, logger="navig_obs")
    codes = iter([9, 0])
    runner.supervise(["bridge"], spawn=lambda a: next(codes), sleep=lambda s: None, clock=lambda: 0.0)
    assert "bridge exited (9) — restarting in 5s" in caplog.text


def test_heartbeat_logs_while_the_bridge_holds(caplog):
    caplog.set_level(logging.INFO, logger="navig_obs")

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run_bridge(ShowSettings(enabled=True), bridge_factory=FakeBridge,
                                                     stop=stop, heartbeat_seconds=0.01))
        await asyncio.sleep(0.05)
        stop.set()
        await task

    asyncio.run(scenario())
    assert "obs-show: alive" in caplog.text


def test_crash_logging_records_an_uncaught_error(tmp_path, monkeypatch):
    import sys
    import threading

    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    handler = runner.attach_log_file(tmp_path / "show-run.log")
    try:
        runner.install_crash_logging(tmp_path / "show-run.log")
        try:
            raise RuntimeError("boom-under-pythonw")
        except RuntimeError:
            sys.excepthook(*sys.exc_info())
        t = threading.Thread(target=lambda: (_ for _ in ()).throw(ValueError("thread-boom")), name="poller")
        t.start()
        t.join()
        handler.flush()
        text = (tmp_path / "show-run.log").read_text(encoding="utf-8")
        assert "obs-show: crashed" in text and "boom-under-pythonw" in text
        assert "thread poller crashed" in text and "thread-boom" in text
    finally:
        import faulthandler

        faulthandler.disable()
        logging.getLogger("navig_obs").removeHandler(handler)
        handler.close()


def test_install_entry_runs_the_supervisor():
    assert autostart_command(r"C:\Py\python.exe", "show run --supervise").endswith("-m navig obs show run --supervise")


# ── the moment route rides with the runner (lived only in the gateway until 2026-12-17) ──
class MomentBridge(FakeBridge):
    def __init__(self, settings):
        super().__init__(settings)
        self.moments: list[dict] = []

    def moment_soon(self, payload):
        self.moments.append(payload)

    def status(self):
        return {"momentsReady": True, "feed": "https://secret.example/feed", "last": {"x": 1}}


def test_the_runner_serves_the_character_moment_route(unused_port):
    import aiohttp

    made: list[MomentBridge] = []

    def factory(s):
        made.append(MomentBridge(s))
        return made[-1]

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run_bridge(
            ShowSettings(enabled=True), bridge_factory=factory, stop=stop, port=unused_port))
        base = f"http://127.0.0.1:{unused_port}"
        page = {"Origin": "http://absolute"}
        async with aiohttp.ClientSession() as http:
            for _ in range(50):  # the site binds after the bridge starts
                try:
                    async with http.get(f"{base}/api/deck/obs/show") as r:
                        probe = await r.json()
                    break
                except aiohttp.ClientConnectionError:
                    await asyncio.sleep(0.05)
            async with http.post(f"{base}/obs/character/moment", data='{"kind": "hacker"}',
                                 headers=page) as r:
                new = r.status
            async with http.post(f"{base}/obs/pigeon/moment", data='{"kind": "lag"}',
                                 headers=page) as r:
                legacy = r.status
            async with http.post(f"{base}/obs/character/moment", data="{}",
                                 headers={"Origin": "https://evil.example"}) as r:
                foreign = r.status
        stop.set()
        await task
        return probe, new, legacy, foreign

    probe, new, legacy, foreign = asyncio.run(scenario())
    # the installer's probe sees the route is ready — and nothing else of the bridge
    assert probe == {"running": True, "momentsReady": True}
    assert (new, legacy, foreign) == (204, 204, 403)
    assert made[0].moments == [{"kind": "hacker"}, {"kind": "lag"}]
    assert made[0].events == ["start", "stop"]


def test_a_busy_port_costs_the_route_not_the_bridge(unused_port, caplog):
    import socket

    held = socket.socket()
    held.bind(("127.0.0.1", unused_port))
    held.listen(1)
    made: list[MomentBridge] = []

    def factory(s):
        made.append(MomentBridge(s))
        return made[-1]

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run_bridge(
            ShowSettings(enabled=True), bridge_factory=factory, stop=stop, port=unused_port))
        await asyncio.sleep(0.2)
        stop.set()
        await task

    try:
        with caplog.at_level(logging.WARNING):
            asyncio.run(scenario())
    finally:
        held.close()
    assert made[0].events == ["start", "stop"]
    assert "moment route NOT served" in caplog.text


@pytest.mark.parametrize("raw,want", [(None, 8790), ("0", 0), ("9123", 9123), ("abc", 8790), ("99999", 8790)])
def test_moment_port(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv("NAVIG_OBS_MOMENT_PORT", raising=False)
        monkeypatch.setattr(runner, "_cfg", lambda key: None)
    else:
        monkeypatch.setenv("NAVIG_OBS_MOMENT_PORT", raw)
    assert runner.moment_port() == want
