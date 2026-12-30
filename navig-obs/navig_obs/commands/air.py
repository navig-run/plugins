"""`navig obs air` — take the show's one stream from the VPS onto this PC, and give it back.

The show's always-on stream is rendered and encoded on a VPS (the broadcaster
daemon) and pushed to ONE fan-out ingest. One ingest takes one publisher, so
being on camera means the PC streams *instead* (plan 20 step 6): OBS pushes to
the SAME ingest, and the platforms never see which machine sends.

The hand-over is an **air lease** on the show's API, declared by the show
profile's ``air`` section (``api``, ``switchPath``, ``leasePath``,
``stagePath``; ``POST <leasePath>`` with the daemon's bearer):

    navig obs air status              # who encodes: vps | pc; OBS on air?
    navig obs air take --dry-run      # the plan, nothing touched
    navig obs air take                # lease → daemon stands down → OBS streams;
                                      # renews while OBS streams (Ctrl+C gives back)
    navig obs air give                # stop OBS's stream, lease back to the VPS
    navig obs air watch [--install]   # OBS's own Start/Stop Streaming drive the lease

`take` renews the lease only while OBS reports `outputActive`. OBS stopped,
crashed, or this terminal closed — the lease lapses and the VPS pushes again by
itself; nobody has to remember a switch.

Secrets never print and never sit in argv. They resolve, in order, from:

| what     | env (tests/ops)          | vault (`navig vault get --raw`) |
|----------|--------------------------|---------------------------------|
| token    | NAVIG_OBS_AIR_TOKEN      | profile ``air.vault.token``     |
| ingest   | NAVIG_OBS_AIR_INGEST     | profile ``air.vault.ingest``    |

`ingest` is the full `rtmp(s)://host/app/<key>` URL the VPS daemon pushes to
**for the always-on channel** — the channel's own YouTube stream key
(`rtmps://a.rtmps.youtube.com:443/live2/<YOUTUBE_STREAM_KEY>`), NOT its
`RTMP_URL`: the daemon ranks `key → api → env` for ambient and puts the
Streamster fan-out (`RTMP_URL`) first only for events. Pointing the PC at
`RTMP_URL` sends its picture to the fan-out while YouTube sees a gap (measured
2026-12-01: the broadcast auto-stopped). The last path segment is the stream
key. The API base is NAVIG_OBS_AIR_API, else the profile's ``air.api``.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Annotated, Any, Callable

import typer

from navig_obs.commands._common import console, emit, fail, kv_table, notice, ok, request, request_optional, target

LEASE_TTL_S = 90
RENEW_EVERY_S = 30
RENEW_MAX_FAILURES = 2  # the second miss is 60 s after the last renewal: 30 s margin
# The daemon polls the public switch every 10 s and the switch is cached for
# 10 s: ~20 s after the lease is taken the VPS has stood down.
HANDOFF_WAIT_S = 25
USER_AGENT = "navig-obs/air"

air_app = typer.Typer(
    name="air",
    help="Take the show's stream onto this PC (the air lease) and give it back.",
    no_args_is_help=True,
)


# ── secrets + api ────────────────────────────────────────────────────────────
def _secret(env: str, vault_path: str) -> str | None:
    value = os.environ.get(env)
    if value:
        return value.strip()
    try:
        out = subprocess.run(
            ["navig", "vault", "get", vault_path, "--raw"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = (out.stdout or "").strip()
    return value if out.returncode == 0 and value else None


def _air(key: str) -> str:
    from navig_obs.show import profile as profile_mod

    return profile_mod.active().text(f"air.{key}")


def api_base() -> str:
    return (os.environ.get("NAVIG_OBS_AIR_API") or _air("api")).rstrip("/")


def _path(key: str) -> str:
    """One of the profile's air-lease routes; a show without one cannot lease."""
    path = _air(key)
    if not path:
        fail(f"the show profile declares no air.{key} — this show has no air lease")
    return path


def vault_paths() -> tuple[str, str]:
    """(token, ingest) vault paths from the profile's ``air.vault``."""
    return _air("vault.token"), _air("vault.ingest")


def _http(method: str, path: str, *, token: str | None = None, body: dict | None = None) -> dict[str, Any]:
    data = json.dumps(body).encode() if body is not None else None
    base = api_base()
    if not base:
        fail("no air API: set the show profile's air.api (or NAVIG_OBS_AIR_API)")
    req = urllib.request.Request(f"{base}{path}", data=data, method=method)
    req.add_header("accept", "application/json")
    # The API's edge refuses urllib's default User-Agent with a 403
    # (measured 2026-11-30); name the caller instead.
    req.add_header("user-agent", USER_AGENT)
    if data is not None:
        req.add_header("content-type", "application/json")
    if token:
        req.add_header("authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as res:  # noqa: S310 — fixed https base
            return json.loads(res.read().decode() or "{}")
    except urllib.error.HTTPError as err:
        if err.code == 404 and token:
            fail(f"the API refused the broadcaster token (404) — the vault's {vault_paths()[0]} is not the VPS one")
        fail(f"the API answered HTTP {err.code} on {path}")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
        fail(f"cannot reach the show API at {api_base()}: {err}")
    raise AssertionError("unreachable")  # fail() exits


# Swappable in tests (no network).
http: Callable[..., dict[str, Any]] = _http
sleep: Callable[[float], None] = time.sleep


def split_ingest(url: str) -> tuple[str, str]:
    """`rtmp://host/app/KEY` → (`rtmp://host/app`, `KEY`). The key is the last segment."""
    url = url.strip()
    if not url.startswith(("rtmp://", "rtmps://")):
        fail(f"the ingest is not an rtmp(s):// URL — check the vault's {vault_paths()[1] or 'ingest'}")
    server, _, key = url.rstrip("/").rpartition("/")
    if not key or server.endswith(":/"):
        fail("the ingest URL carries no stream key in its last segment")
    return server, key


@dataclass
class AirSecrets:
    token: str
    ingest: str


def _secrets() -> AirSecrets:
    vault_token, vault_ingest = vault_paths()
    token = _secret("NAVIG_OBS_AIR_TOKEN", vault_token) if vault_token else _env_only("NAVIG_OBS_AIR_TOKEN")
    ingest = _secret("NAVIG_OBS_AIR_INGEST", vault_ingest) if vault_ingest else _env_only("NAVIG_OBS_AIR_INGEST")
    missing = [
        n for n, v in ((vault_token or "air.vault.token", token), (vault_ingest or "air.vault.ingest", ingest))
        if not v
    ]
    if missing:
        fail(
            "missing in the vault: " + ", ".join(missing) + " — the VPS broadcaster's BROADCASTER_TOKEN "
            "and RTMP_URL; store them with `navig vault set <path> --stdin` (never on argv)"
        )
    return AirSecrets(token=token or "", ingest=ingest or "")


def _env_only(env: str) -> str | None:
    value = os.environ.get(env)
    return value.strip() if value else None


def _switch() -> dict[str, Any]:
    return http("GET", _path("switchPath"))


def _vps_on_air() -> bool | None:
    """Is the VPS daemon pushing right now? None when the switch cannot be read."""
    try:
        sw = _switch()
    except (Exception, typer.Exit):  # noqa: BLE001 — unknown means "assume it is"
        return None
    if sw.get("encoder") == "pc":
        return False
    return bool(sw.get("streaming"))


def _lease(token: str, hold: bool) -> dict[str, Any]:
    return http("POST", _path("leasePath"), token=token, body={"hold": hold, "ttlSeconds": LEASE_TTL_S})


def _obs_recording() -> bool | None:
    st = request_optional("GetRecordStatus")
    return None if st is None else bool(st.get("outputActive"))


def _start_local_record() -> bool:
    """The VPS records nothing while this PC holds the air: record locally. True = we started it."""
    if _obs_recording():
        notice("OBS is already recording — keeping that recording")
        return False
    if request_optional("StartRecord") is None:
        notice("could not start a local recording — the stream goes on without one")
        return False
    ok("recording locally while this PC holds the air")
    return True


def _stop_local_record(ours: bool) -> None:
    if ours and request_optional("StopRecord") is not None:
        ok("local recording stopped")


def _obs_streaming() -> bool | None:
    st = request_optional("GetStreamStatus")
    return None if st is None else bool(st.get("outputActive"))


# ── status ───────────────────────────────────────────────────────────────────
@air_app.command("status")
def air_status(as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON.")] = False) -> None:
    """Who encodes the show's stream right now, and is this OBS on air."""
    sw = _switch()
    data = {
        "encoder": sw.get("encoder") or "vps",
        "vpsStreaming": bool(sw.get("streaming")),
        "ambient": bool(sw.get("ambient")),
        "session": bool(sw.get("session")),
        "obsStreaming": _obs_streaming(),
        "api": api_base(),
    }

    def _render(d: dict) -> None:
        obs = d["obsStreaming"]
        console.print(
            kv_table(
                "air",
                [
                    ("encoder", "● this PC" if d["encoder"] == "pc" else "● the VPS"),
                    ("VPS pushing", "yes" if d["vpsStreaming"] else "no"),
                    ("always-on", "on" if d["ambient"] else "off"),
                    ("OBS streaming", "unreachable" if obs is None else ("yes" if obs else "no")),
                ],
            )
        )

    emit(data, _render, as_json=as_json)


# ── take ─────────────────────────────────────────────────────────────────────
@air_app.command("take")
def air_take(
    stage_source: Annotated[
        str | None,
        typer.Option("--stage-source", help="Browser source to point at the keyed stage URL (e.g. the main scene's)."),
    ] = None,
    handoff_wait: Annotated[float, typer.Option("--handoff-wait", help="Seconds for the VPS to stand down.")] = HANDOFF_WAIT_S,
    once: Annotated[bool, typer.Option("--once", help="Take the air and exit; no renewals (the lease lapses in ~90 s).")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show the plan; touch nothing.")] = False,
) -> None:
    """Take the stream: lease → VPS stands down → OBS streams to the same ingest; renew while on air."""
    sec = _secrets()
    server, _key = split_ingest(sec.ingest)
    host = server.split("://", 1)[1].split("/", 1)[0]
    sw = _switch()
    plan = [
        f"point OBS's stream at {server.split('://', 1)[0]}://{host}/… (key from the vault, never printed)",
        *( [f"point browser source '{stage_source}' at the stage with a fresh door key"] if stage_source else [] ),
        f"take the air lease ({LEASE_TTL_S} s) — the VPS stands down within ~{handoff_wait:.0f} s",
        "start OBS's stream and confirm it is on air",
        "record locally (the VPS records nothing while this PC holds the air)",
        "keep renewing every 30 s while OBS streams; Ctrl+C gives the air back" if not once else "exit (no renewals)",
    ]
    if dry_run:
        console.print(f"[bold]air take — dry run[/bold] (now: encoder={sw.get('encoder') or 'vps'})")
        for i, step in enumerate(plan, 1):
            console.print(f"  {i}. {step}")
        return

    if _obs_streaming() is None:
        fail("cannot reach OBS — start OBS with obs-websocket enabled (`navig obs doctor`)")
    if _obs_streaming():
        fail("OBS is already streaming somewhere — stop it first (`navig obs stream stop`)")

    # obs-websocket 5 names: Get/SetStreamServiceSettings (Get/SetStreamSettings
    # do not exist and answer code 204 "unknown request type").
    current = request("GetStreamServiceSettings")
    settings = dict(current.get("streamServiceSettings") or {}) if current.get("streamServiceType") == "rtmp_custom" else {}
    settings.update({"server": server, "key": _key, "use_auth": False})
    request("SetStreamServiceSettings", {"streamServiceType": "rtmp_custom", "streamServiceSettings": settings})
    ok(f"OBS streams to {host} (key set, not shown)")

    if stage_source:
        stage = http("GET", _path("stagePath"), token=sec.token)
        url = stage.get("stageUrl")
        if not url or not stage.get("key"):
            fail("the API minted no stage door key (no_stage_secret) — the stage would show its backstage plate")
        request("SetInputSettings", {"inputName": stage_source, "inputSettings": {"url": url}})
        ok(f"'{stage_source}' shows the stage (door key valid ~24 h)")

    _lease(sec.token, True)
    ok("air lease taken — the VPS is standing down")
    sleep(handoff_wait)

    request("StartStream")
    from navig_obs.commands.output import _confirm_started

    try:
        _confirm_started("GetStreamStatus", "streaming")
    except typer.Exit:
        _lease(sec.token, False)
        notice("air handed back to the VPS")
        raise
    ok("on air from this PC")
    recording = _start_local_record()
    if once:
        notice(f"--once: the lease lapses in ~{LEASE_TTL_S} s unless `air take` renews it")
        return
    _hold(sec.token, recording)


def _hold(token: str, recording: bool = False) -> None:
    """Renew while OBS streams; the moment it stops, give the air back (and stop our recording)."""
    failed = 0
    try:
        while True:
            sleep(RENEW_EVERY_S)
            if not _obs_streaming():
                # Recording first: a failed lease call must not leave it running.
                _stop_local_record(recording)
                _lease(token, False)
                notice("OBS stopped streaming — the air is back with the VPS")
                return
            try:
                _lease(token, True)
                failed = 0
            except typer.Exit:
                failed += 1
                if failed < RENEW_MAX_FAILURES:
                    notice("the air lease was not renewed — retrying")
                    continue
                # Stop while the lease still holds: once it lapses the VPS
                # publishes to the same ingest OBS is on.
                request_optional("StopStream")
                _stop_local_record(recording)
                fail("the air lease could not be renewed — OBS stream stopped before the lease lapsed")
    except KeyboardInterrupt:
        request_optional("StopStream")
        _stop_local_record(recording)
        _lease(token, False)
        ok("stream stopped — the air is back with the VPS")


# ── give ─────────────────────────────────────────────────────────────────────
@air_app.command("give")
def air_give() -> None:
    """Stop OBS's stream and hand the air back to the VPS at once."""
    sec = _secrets()
    if _obs_streaming():
        request("StopStream")
        ok("OBS stream stopped")
    _lease(sec.token, False)
    ok("the air is back with the VPS (it resumes on its next poll)")


# ── watch: OBS's own Start/Stop buttons drive the lease ──────────────────────
WATCH_TICK_S = 1.0
STAGE_REFRESH_S = 12 * 3600  # stage door keys live 24-48 h
AUTOSTART_TASK = "NAVIG OBS air watch"


class _Soft(Exception):
    """A lease call that failed — the keeper retries; the watcher never exits."""


def _soft_lease(token: str) -> Callable[[bool], None]:
    def lease(hold: bool) -> None:
        try:
            _lease(token, hold)
        except typer.Exit as exc:  # _http reports through fail(); keep running
            raise _Soft(f"lease {'take' if hold else 'give'} refused") from exc

    return lease


def ingest_matches(service: dict[str, Any] | None, ingest: str) -> bool | None:
    """Does OBS's stream service point at the show's ingest? None = cannot tell."""
    if not service:
        return None
    settings = service.get("streamServiceSettings") or {}
    server, key = split_ingest(ingest)
    obs_server = str(settings.get("server") or "").rstrip("/")
    return obs_server == server.rstrip("/") and str(settings.get("key") or "") == key


@air_app.command("watch")
def air_watch(
    install: Annotated[bool, typer.Option("--install", help="Start the watcher at every sign-in, and now (Windows).")] = False,
    uninstall: Annotated[bool, typer.Option("--uninstall", help="Stop starting it at sign-in.")] = False,
) -> None:
    """Follow OBS's Start/Stop Streaming: take the air while OBS streams to the show, give it back on stop.

    Runs until stopped. OBS closed is fine — it waits and reconnects. Streaming
    to any other destination never touches the air. Once OBS is live on the air
    it took, it plays the go-live opening (`obs.show.opening`; README).
    """
    if install or uninstall:
        _autostart(install=install)
        return

    from navig_obs.engine.client import ObsClient
    from navig_obs.show.airkeeper import AirKeeper
    from navig_obs.show.runner import AlreadyRunning, RunLock
    from navig_obs.show.settings import state_dir
    from navig_obs.show.tally import TallyWatch

    # One watcher per machine: two would both take the lease and both cut to the
    # opening and the outro (two ran side by side on 2026-12-05 after a restart).
    lock = RunLock(state_dir() / "air-watch.lock")
    try:
        lock.acquire()
    except AlreadyRunning as exc:
        fail(f"{exc} — one air watcher per machine", code=3)

    sec = _secrets()
    split_ingest(sec.ingest)  # fail early on a broken vault entry
    t = target()

    def factory() -> ObsClient:
        return ObsClient(t.host, t.port, t.password, connect_timeout=2.0, request_timeout=5.0)

    from navig_obs.show.settings import load_settings

    hold_first = load_settings().air_hold_first
    keeper = AirKeeper(
        lease=_soft_lease(sec.token),
        is_ours=lambda: ingest_matches(request_optional("GetStreamServiceSettings"), sec.ingest),
        start_stream=lambda: request("StartStream"),
        # The hold-first hand-over is opt-in (obs.show.air_hold_first): by default
        # the lease is taken as OBS starts and the VPS stands down within ~8 s.
        stop_stream=(lambda: request("StopStream")) if hold_first else None,
        vps_on_air=_vps_on_air if hold_first else None,
        is_recording=_obs_recording,
        set_recording=lambda on: request("StartRecord" if on else "StopRecord"),
    )
    keeper.on_air = lambda: start_opening(factory, keeper.log.append)
    outro = OutroTrigger(factory, keeper)
    watch = TallyWatch(factory, on_change=keeper.on_state, on_scene=outro.scene_changed)
    watch.start()
    from navig_obs.commands.studio_layers import refresh_stage

    next_stage = 0.0  # re-key the live map on start, then twice a day
    ok("watching OBS — Start Streaming to the show takes the air, Stop gives it back (Ctrl+C to quit)")
    seen = 0
    try:
        while True:
            sleep(WATCH_TICK_S)
            now = time.monotonic()
            keeper.tick(now)
            if now >= next_stage and watch.tally.obs:
                next_stage = now + STAGE_REFRESH_S
                try:
                    c = factory()
                    c.connect()
                    try:
                        state = refresh_stage(c, sec.token)
                    finally:
                        c.close()
                    keeper.log.append(f"live map: {state}")
                except (Exception, typer.Exit) as exc:  # noqa: BLE001 — retried next round
                    next_stage = now + 300
                    keeper.log.append(f"live map not re-keyed ({exc}); retrying in 5 min")
            for line in keeper.log[seen:]:
                stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                console.print(f"[dim]{stamp[11:]}[/dim] {line}")
                _log_line(f"{stamp} {line}")
            seen = len(keeper.log)
    except KeyboardInterrupt:
        pass
    finally:
        watch.stop()
        lock.release()
        held = keeper.holds
        released = keeper.release(time.monotonic())
        if held and released:
            notice("watcher stopped — the air is back with the VPS")
        elif held:
            notice("watcher stopped — the lease lapses by itself within 90 s")


def run_opening_once(factory: Callable[[], Any], log: Callable[[str], None]) -> None:
    """The go-live opening on its own short-lived OBS session; every outcome is logged."""
    from navig_obs.show.opening import clear_of_outro, load_opening, run_opening
    from navig_obs.show.outro import load_outro
    from navig_obs.show.settings import load_settings

    try:
        s = load_opening(load_settings().opening)
        if not s.enabled:
            log("opening off (obs.show.opening.enabled = false)")
            return
        log("on air — the opening runs: signal lost → opening title → back to the stage")
        c = factory()
        c.connect()
        try:
            done = run_opening(c, clear_of_outro(s, load_outro(load_settings().outro)), log=log)
        finally:
            c.close()
        if done:
            log(f"opening done ({len(done)} steps)")
    except Exception as exc:  # noqa: BLE001 — the opening never costs the air
        log(f"opening failed ({exc})")


class OutroTrigger:
    """Cutting to the sign-off scene while this PC holds the air ends the show
    with the outro (``show/outro.py``) — once at a time, in the background."""

    def __init__(self, factory: Callable[[], Any], keeper: Any) -> None:
        import threading

        self.factory = factory
        self.keeper = keeper
        self.busy = threading.Event()

    def scene_changed(self) -> None:
        if self.busy.is_set() or not self.keeper.on_our_air:
            return
        import threading

        threading.Thread(target=self._maybe_run, name="obs-outro", daemon=True).start()

    def _maybe_run(self) -> None:
        from navig_obs.show.outro import load_outro, program_scene, run_outro
        from navig_obs.show.settings import load_settings

        log = self.keeper.log.append
        if self.busy.is_set():
            return
        self.busy.set()
        try:
            s = load_outro(load_settings().outro)
            if not s.enabled or not s.scene:
                return
            c = self.factory()
            c.connect()
            try:
                if program_scene(c) != s.scene or not self.keeper.on_our_air:
                    return
                stream = self.keeper.stream_ends
                log(f"ending — the outro runs on '{s.scene}' ({s.hold_s + s.handback_s:g} s), then OBS stops")
                run_outro(c, s, end_air=self.keeper.end_air, log=log,
                          same_stream=lambda: self.keeper.stream_ends == stream)
            finally:
                c.close()
        except Exception as exc:  # noqa: BLE001 — the outro never costs the show
            log(f"outro failed ({exc})")
        finally:
            self.busy.clear()


def start_opening(factory: Callable[[], Any], log: Callable[[str], None]) -> None:
    """Run the opening in the background: the keeper's tick loop never waits ~10 s."""
    import threading

    threading.Thread(target=run_opening_once, args=(factory, log), name="obs-opening", daemon=True).start()


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_command(executable: str, verb: str = "air watch") -> str:
    """The sign-in command: the windowless interpreter beside `executable`."""
    from pathlib import Path

    exe = Path(executable)
    pythonw = exe.with_name("pythonw.exe")
    launcher = pythonw if pythonw.exists() else exe
    return f'"{launcher}" -m navig obs {verb}'


def start_detached(command: str, *, flags: int | None = None) -> subprocess.Popen:
    """Start the Run-key command line now, windowless and detached.

    The string goes to CreateProcess as-is — the same parsing the Run key gets
    at sign-in. Splitting it first (``shlex.split(posix=False)``) kept the quotes
    around the interpreter path, so ``--install`` wrote the key and then failed
    with WinError 2 instead of starting.
    """
    if flags is None:
        flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
    return subprocess.Popen(command, creationflags=flags, close_fds=True,  # noqa: S603
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _autostart(
    *,
    install: bool,
    task: str = AUTOSTART_TASK,
    verb: str = "air watch",
    label: str = "the air watcher",
    log_path: Any = None,
) -> None:
    """Start `navig obs <verb>` (default `air watch`) at every sign-in, with no window.

    The per-user Run key (HKCU), not a scheduled task: an ONLOGON task needs
    administrator rights, the Run key does not, and it is what any app that
    "starts with Windows" uses. --install also starts it now.
    """
    import sys

    if sys.platform != "win32":
        fail(f"--install is Windows-only; run `navig obs {verb}` under your own supervisor")
    import winreg

    if not install:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, task)
        except FileNotFoundError:
            fail(f"'{task}' is not set to start at sign-in")
        ok(f"{label} no longer starts at sign-in (a running one stops at sign-out or with Task Manager)")
        return
    command = autostart_command(sys.executable, verb)
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, task, 0, winreg.REG_SZ, command)
    ok(f"{label} starts at every sign-in ('{task}', no window)")
    start_detached(command)
    ok(f"started now — its log: {log_path or watch_log_path()}")


def watch_log_path():
    from navig_obs.show.settings import state_dir

    return state_dir() / "air-watch.log"


def _log_line(line: str) -> None:
    """The windowless watcher has no console: its lines go to a small file."""
    try:
        path = watch_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 256 * 1024:
            path.replace(path.with_suffix(".log.1"))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
