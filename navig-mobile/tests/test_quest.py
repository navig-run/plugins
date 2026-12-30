"""Meta Quest engine + CLI — fake adb runner, no headset needed."""

from __future__ import annotations

from typer.testing import CliRunner

from navig_mobile.engine import quest as q

# Shape of real `adb devices -l` output (Quest 3 + Fire TV); identifiers are placeholders.
DEVICES = (
    "List of devices attached\n"
    "1WMHH0000000Q3         unauthorized transport_id:4\n"
    "192.168.1.50:5555      device product:raven model:AFTR device:raven transport_id:1\n"
    "192.168.1.20:5555      device product:eureka model:Quest_3 device:eureka transport_id:5\n"
)

# Real VrApi line from Beat Saber with the "quality" profile applied.
VRAPI = (
    "09-30 03:42:04.010  3209 10324 I VrApi   : FPS=120/120,Prd=25ms,Tear=0,"
    "Fov=2D,CPU4/GPU=4/4,1920/545MHz,Temp=37.0C/0.0C,TW=1.58ms\n"
    "09-30 03:42:05.010  3209 10324 I VrApi   : FPS=121/120,Prd=25ms,Fov=2D,"
    "CPU4/GPU=4/4,Temp=37.0C/0.0C\n"
)


class FakeQuest:
    """Minimal stand-in for a headset: honours setprop/getprop, scripted shells."""

    # what `ps -A -o PID,NAME` reports — VrApi lines come from more than one of these
    PS = ("PID NAME\n"
          "3209 com.oculus.vrshell\n"
          "26902 com.oculus.browser\n"
          "1180 com.beatgames.beatsaber")

    def __init__(self, block: set[str] | None = None, logcat: str | None = None):
        self.props: dict[str, str] = {}
        self.block = block or set()
        self.logcat = logcat if logcat is not None else VRAPI
        self.calls: list[list[str]] = []

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "devices":
            return 0, DEVICES
        if args[0] != "shell":
            return 0, ""
        cmd = args[1]
        if cmd.startswith("setprop "):
            _, prop, val = cmd.split(" ", 2)
            if prop not in self.block:
                self.props[prop] = "" if val == "''" else val
            return 0, ""
        if cmd.startswith("getprop "):
            key = cmd.split(" ", 1)[1]
            return 0, {"ro.product.model": "Quest 3", "ro.product.device": "eureka"}.get(
                key, self.props.get(key, ""))
        if cmd.startswith("logcat"):
            return 0, self.logcat
        if cmd.startswith("ps -A"):
            return 0, self.PS
        if cmd.startswith("ip -4"):
            return 0, "inet 192.168.1.20/24 scope global wlan0"
        return 0, ""


def test_parse_adb_devices_finds_only_quest_wifi_first():
    quests = q.find_quests(lambda a: (0, DEVICES))
    assert [d.serial for d in quests] == ["192.168.1.20:5555"]
    assert quests[0].state == "device" and quests[0].is_wifi
    # the USB row has no model: tag while unauthorized, so it is not mistaken for a Quest
    rows = q.parse_adb_devices(DEVICES)
    assert rows[0].state == "unauthorized"


def test_tweaks_props_skip_unset_and_round_trip():
    tw = q.Tweaks(refresh_rate=90, cpu_level=3)
    assert tw.props() == {"debug.oculus.refreshRate": "90", "debug.oculus.cpuLevel": "3"}
    assert q.Tweaks.from_dict(tw.to_dict()) == tw
    assert q.Tweaks.from_dict(q.Tweaks.from_dict(tw.to_dict()).to_dict()) == tw


def test_apply_tweaks_verifies_by_readback():
    dev = FakeQuest(block={"debug.oculus.gpuLevel"})
    res = q.apply_tweaks(dev, q.PROFILES["quality"])
    ok = {r.prop: r.ok for r in res}
    assert ok["debug.oculus.refreshRate"] is True
    assert ok["debug.oculus.gpuLevel"] is False  # rejected write is reported, not hidden


def test_tweaks_missing_after_reboot_then_present():
    dev = FakeQuest()
    tw = q.PROFILES["quality"]
    assert q.tweaks_missing(dev, tw)          # fresh boot: nothing set
    q.apply_tweaks(dev, tw)
    assert not q.tweaks_missing(dev, tw)


def test_reset_clears_everything():
    dev = FakeQuest()
    q.apply_tweaks(dev, q.PROFILES["quality"])
    assert all(r.ok and r.readback == "" for r in q.reset_tweaks(dev))


def test_parse_vrapi_reads_live_fps():
    s = q.parse_vrapi(VRAPI)
    assert (s[0].fps, s[0].target_fps, s[0].foveation, s[0].cpu_gpu, s[0].temp) == (
        "120", "120", "2D", "4/4", "37.0C")
    assert q.parse_vrapi("garbage\nno fps here") == []


def test_scrcpy_args_crop_and_record():
    a = q.scrcpy_args("192.168.1.20:5555", record="x.mp4", window=False, time_limit=8)
    assert "--crop=2064:2208:0:0" in a and "--record=x.mp4" in a and "--no-window" in a
    assert not any(x.startswith("--crop") for x in q.scrcpy_args("s", both_eyes=True))


def test_wifi_ip_and_is_quest():
    dev = FakeQuest()
    assert q.wifi_ip(dev) == "192.168.1.20"
    assert q.is_quest(dev)


def test_cli_tweaks_and_perf(monkeypatch):
    from navig_mobile.commands import quest as cmd
    from navig_mobile.commands.mobile import mobile_app

    dev = FakeQuest()
    saved = {}
    monkeypatch.setattr(cmd, "_runner", lambda serial: (dev, "192.168.1.20:5555"))
    monkeypatch.setattr(cmd.config, "set", lambda k, v: saved.__setitem__(k, v))
    monkeypatch.setattr(cmd.config, "get", lambda k, d=None: saved.get(k, d))
    r = CliRunner().invoke(mobile_app, ["quest", "tweaks", "quality", "--hz", "90"])
    assert r.exit_code == 0, r.output
    assert dev.props["debug.oculus.refreshRate"] == "90"
    assert saved["quest.tweaks"]["refresh_rate"] == 90       # remembered for `watch`
    r = CliRunner().invoke(mobile_app, ["quest", "perf", "--json"])
    assert r.exit_code == 0 and '"fps": "120"' in r.output
    r = CliRunner().invoke(mobile_app, ["quest", "tweaks", "nope"])
    assert r.exit_code == 2


def test_offline_transport_raises_instead_of_returning_error_text():
    import pytest

    def offline(args):
        return 1, "adb.EXE: device offline"

    with pytest.raises(q.QuestOffline):
        q.shell(offline, "getprop ro.product.model")
    with pytest.raises(q.QuestOffline):
        q.status(offline)



# ── sign-in hook: Task Scheduler when it allows it, a Startup shortcut when it does not ─

def _proc(returncode: int, stdout: str = "", stderr: str = ""):
    from types import SimpleNamespace

    return SimpleNamespace(args=["schtasks"], returncode=returncode,
                           stdout=stdout, stderr=stderr)


def _watch_cli(monkeypatch, tmp_path, extra, run, fallback=None):
    """Invoke `quest watch <args>` with Task Scheduler, PowerShell and Startup stubbed.

    Returns ``(result, argvs_seen, fallback_used)``.
    """
    from types import SimpleNamespace

    from navig_mobile.commands import quest as cmd
    from navig_mobile.commands.mobile import mobile_app

    calls: list[list[str]] = []
    used: list[bool] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return run(argv)

    monkeypatch.setattr(cmd, "sys", SimpleNamespace(platform="win32",
                                                    executable=r"C:\Python\python.exe"))
    monkeypatch.setattr(cmd, "_startup_dir", lambda: tmp_path)
    monkeypatch.setattr(cmd, "subprocess", SimpleNamespace(run=fake_run))
    if fallback is not None:
        monkeypatch.setattr(cmd, "_install_startup", lambda: used.append(True) or fallback)
    return CliRunner().invoke(mobile_app, ["quest", "watch", *extra]), calls, used


def test_watch_install_falls_back_to_startup_when_logon_task_denied(monkeypatch, tmp_path):
    """A non-elevated shell cannot register an ONLOGON task — the hook must still install."""
    r, calls, used = _watch_cli(
        monkeypatch, tmp_path, ["--install"],
        lambda argv: _proc(1, stderr="ERROR: Access is denied."),
        fallback=(True, str(tmp_path / "navig quest watch.lnk")))
    assert r.exit_code == 0, r.output
    assert calls[0][:2] == ["schtasks", "/Create"] and used == [True]
    assert "Startup" in r.output


def test_watch_install_prefers_the_scheduled_task(monkeypatch, tmp_path):
    stale = tmp_path / "navig quest watch.lnk"      # a shortcut from an earlier attempt
    stale.write_text("x")
    r, calls, used = _watch_cli(monkeypatch, tmp_path, ["--install"], lambda argv: _proc(0))
    assert r.exit_code == 0, r.output
    assert calls[0][:2] == ["schtasks", "/Create"] and used == []
    assert "sign-in" in r.output
    assert "/SC" in calls[0] and "ONLOGON" in calls[0]
    assert not stale.exists()                       # one hook, not two


def test_watch_install_fails_when_no_hook_can_be_created(monkeypatch, tmp_path):
    r, calls, used = _watch_cli(
        monkeypatch, tmp_path, ["--install"],
        lambda argv: _proc(1, stderr="ERROR: Access is denied."),
        fallback=(False, "shortcut not written"))
    assert r.exit_code == 1


def test_watch_uninstall_removes_task_and_shortcut(monkeypatch, tmp_path):
    from navig_mobile.commands import quest as cmd

    lnk = tmp_path / "navig quest watch.lnk"
    lnk.write_text("x")
    r, calls, used = _watch_cli(monkeypatch, tmp_path, ["--uninstall"],
                                lambda argv: _proc(0))
    assert r.exit_code == 0, r.output
    assert calls[0][:2] == ["schtasks", "/Delete"]
    assert not lnk.exists() and "Removed" in r.output
    assert cmd._lnk_path() == lnk


def test_watch_uninstall_says_so_when_nothing_is_installed(monkeypatch, tmp_path):
    r, calls, used = _watch_cli(monkeypatch, tmp_path, ["--uninstall"],
                                lambda argv: _proc(1, stderr="not found"))
    assert r.exit_code == 0 and "Nothing" in r.output


def test_install_startup_encodes_a_hidden_watch_command(monkeypatch, tmp_path):
    """The shortcut writer must hand PowerShell a decodable script that points at watch."""
    import base64
    from types import SimpleNamespace

    from navig_mobile.commands import quest as cmd

    seen: dict[str, str] = {}

    def fake_run(argv, **kwargs):
        assert argv[0] == "powershell.exe" and "-EncodedCommand" in argv
        seen["script"] = base64.b64decode(argv[-1]).decode("utf-16-le")
        (tmp_path / "navig quest watch.lnk").write_text("")
        return _proc(0)

    monkeypatch.setattr(cmd, "_startup_dir", lambda: tmp_path)
    monkeypatch.setattr(cmd, "subprocess", SimpleNamespace(run=fake_run))
    ok, detail = cmd._install_startup()
    assert ok and detail.endswith("navig quest watch.lnk")
    script = seen["script"]
    assert "WScript.Shell" in script and "CreateShortcut" in script
    assert "quest watch" in script and "-WindowStyle Hidden" in script

    monkeypatch.setattr(cmd, "subprocess",
                        SimpleNamespace(run=lambda *a, **k: _proc(1, stderr="boom")))
    ok, detail = cmd._install_startup()
    assert not ok and "boom" in detail


def test_watch_target_is_powershell_running_watch_hidden():
    from navig_mobile.commands import quest as cmd

    prog, args = cmd._watch_target()
    assert prog == "powershell.exe"
    assert "-NoProfile" in args and "-WindowStyle Hidden" in args and "quest watch" in args


# ── first-time connect: the unauthorized USB row has no model yet ───────────────

class FirstPlug(FakeQuest):
    """A headset plugged in for the first time: anonymous until 'Allow' is tapped."""

    def __init__(self, model: str = "Quest 3", allow_after: int = 2):
        super().__init__()
        self.model = model
        self.listings = 0
        self.allow_after = allow_after

    def __call__(self, args):
        if args[0] == "devices":
            self.listings += 1
            if self.listings < self.allow_after:
                return 0, "List of devices attached\n1WMHH0000000Q3  unauthorized transport_id:4\n"
            return 0, ("List of devices attached\n"
                       "1WMHH0000000Q3  device product:eureka model:Quest_3 device:eureka\n"
                       "192.168.1.20:5555  device product:eureka model:Quest_3 device:eureka\n")
        if args[0] == "shell" and args[1] == "getprop ro.product.model":
            self.calls.append(args)
            return 0, self.model
        if args[0] == "shell" and args[1] == "getprop ro.product.device":
            self.calls.append(args)
            return 0, "eureka" if "Quest" in self.model else "raven"
        return super().__call__(args)


def _connect(monkeypatch, dev):
    from navig_mobile.commands import quest as cmd
    from navig_mobile.commands.mobile import mobile_app

    saved: dict = {}
    monkeypatch.setattr(cmd, "_adb", lambda: "adb")
    monkeypatch.setattr(q, "make_runner", lambda adb, serial=None, timeout=60: dev)
    monkeypatch.setattr(cmd.time, "sleep", lambda s: None)
    monkeypatch.setattr(cmd.config, "set", lambda k, v: saved.__setitem__(k, v))
    monkeypatch.setattr(cmd.config, "get", lambda k, d=None: saved.get(k, d))
    return CliRunner().invoke(mobile_app, ["quest", "connect", "--wait", "30"])


def test_find_quests_can_keep_an_unidentified_usb_row():
    unauth = "List of devices attached\n1WMHH0000000Q3  unauthorized transport_id:4\n"
    assert q.find_quests(lambda a: (0, unauth)) == []
    kept = q.find_quests(lambda a: (0, unauth), include_unidentified=True)
    assert [d.serial for d in kept] == ["1WMHH0000000Q3"] and kept[0].unidentified


def test_connect_waits_for_a_first_time_headset_to_be_authorized(monkeypatch):
    dev = FirstPlug()
    r = _connect(monkeypatch, dev)
    assert r.exit_code == 0, r.output
    assert ["tcpip", "5555"] in dev.calls


def test_connect_refuses_an_authorized_device_that_is_not_a_quest(monkeypatch):
    dev = FirstPlug(model="AFTR")
    r = _connect(monkeypatch, dev)
    assert r.exit_code == 1, r.output
    assert ["tcpip", "5555"] not in dev.calls


# ── mirror crop follows the headset's own frame ────────────────────────────────

def _headset(wm: str, device: str):
    def run(args):
        cmd = args[1] if args[0] == "shell" else ""
        if cmd == "wm size":
            return 0, wm
        if cmd == "getprop ro.product.device":
            return 0, device
        return 0, ""
    return run


def test_eye_crop_is_half_the_reported_frame():
    assert q.eye_crop(_headset("Physical size: 4128x2208", "eureka")) == "2064:2208:0:0"
    assert q.eye_crop(_headset("Physical size: 3664x1920", "hollywood")) == "1832:1920:0:0"
    # an override size is what scrcpy captures
    assert q.eye_crop(_headset("Physical size: 4128x2208\nOverride size: 3664x1920",
                               "eureka")) == "1832:1920:0:0"


def test_eye_crop_falls_back_to_the_model_then_to_none():
    assert q.eye_crop(_headset("", "panther")) == "1832:1920:0:0"
    assert q.eye_crop(_headset("", "hollywood")) == "1832:1920:0:0"
    assert q.eye_crop(_headset("", "unknownvr")) is None


def test_scrcpy_args_use_the_given_crop():
    assert "--crop=1832:1920:0:0" in q.scrcpy_args("s", crop="1832:1920:0:0")
    assert not any(x.startswith("--crop") for x in q.scrcpy_args("s", crop=None))


def test_mirror_crops_a_quest_2_to_its_own_eye(monkeypatch):
    from types import SimpleNamespace

    import navig_mobile.tools as tools
    from navig_mobile.commands import quest as cmd
    from navig_mobile.commands.mobile import mobile_app

    seen: list[list[str]] = []
    monkeypatch.setattr(tools, "find_binary", lambda name: "scrcpy")
    monkeypatch.setattr(cmd, "_runner", lambda serial: (
        _headset("Physical size: 3664x1920", "hollywood"), "192.168.1.20:5555"))
    monkeypatch.setattr(cmd, "subprocess",
                        SimpleNamespace(run=lambda argv, **k: seen.append(list(argv))
                                        or SimpleNamespace(returncode=0)))
    r = CliRunner().invoke(mobile_app, ["quest", "mirror"])
    assert r.exit_code == 0, r.output
    assert "--crop=1832:1920:0:0" in seen[0]


def test_perf_json_follow_emits_one_parseable_object_per_line(monkeypatch):
    import json

    from navig_mobile.commands import quest as cmd
    from navig_mobile.commands.mobile import mobile_app

    dev = FakeQuest()
    clock = iter([0.0, 0.0, 6.0, 12.0])  # end = 0+10; checks at 0, 6, 12 → three passes
    monkeypatch.setattr(cmd, "_runner", lambda serial: (dev, "192.168.1.20:5555"))
    monkeypatch.setattr(cmd.time, "time", lambda: next(clock))
    monkeypatch.setattr(cmd.time, "sleep", lambda s: None)
    r = CliRunner().invoke(mobile_app, ["quest", "perf", "--json", "--follow", "10"])
    assert r.exit_code == 0, r.output
    lines = [ln for ln in r.output.splitlines() if ln.strip()]
    assert len(lines) == 6  # 2 samples x 3 passes
    assert all(isinstance(json.loads(ln), dict) for ln in lines)


def test_mirror_propagates_a_scrcpy_failure(monkeypatch):
    from types import SimpleNamespace

    import navig_mobile.tools as tools
    from navig_mobile.commands import quest as cmd
    from navig_mobile.commands.mobile import mobile_app

    monkeypatch.setattr(tools, "find_binary", lambda name: "scrcpy")
    monkeypatch.setattr(cmd, "_runner", lambda serial: (
        _headset("Physical size: 3664x1920", "hollywood"), "192.168.1.20:5555"))
    monkeypatch.setattr(cmd, "subprocess",
                        SimpleNamespace(run=lambda argv, **k: SimpleNamespace(returncode=1)))
    r = CliRunner().invoke(mobile_app, ["quest", "mirror"])
    assert r.exit_code == 1, r.output


class _OfflineWifiQuest(FakeQuest):
    """The remembered Wi-Fi row lingers `offline` until `adb connect` revives it."""

    def __init__(self):
        super().__init__()
        self.connected = False

    def __call__(self, args):
        if args[0] == "connect":
            self.calls.append(args)
            self.connected = True
            return 0, "connected to 192.168.1.20:5555"
        if args[0] == "devices":
            self.calls.append(args)
            state = "device" if self.connected else "offline"
            return 0, ("List of devices attached\n"
                       f"192.168.1.20:5555  {state} product:eureka model:Quest_3 device:eureka\n")
        return super().__call__(args)


def test_watch_reconnects_a_remembered_transport_that_is_offline(monkeypatch):
    from navig_mobile.commands import quest as cmd

    dev = _OfflineWifiQuest()
    monkeypatch.setattr(q, "make_runner", lambda adb, serial=None, timeout=60: dev)
    monkeypatch.setattr(cmd.config, "get", lambda k, d=None: {"quest.last_ip": "192.168.1.20"}.get(k, d))
    monkeypatch.setattr(cmd, "_saved_tweaks", lambda: None)

    assert cmd._watch_once("adb") == "ok"
    assert ["connect", "192.168.1.20:5555"] in dev.calls


class _UsbOnlyQuest(FakeQuest):
    """A USB-attached Quest whose `adb tcpip` / `adb connect` can be made to fail."""

    def __init__(self, tcpip_rc=0, connect_rc=0):
        super().__init__()
        self.tcpip_rc, self.connect_rc = tcpip_rc, connect_rc
        self.wifi_up = False

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "tcpip":
            return self.tcpip_rc, "" if self.tcpip_rc == 0 else "error: no devices"
        if args[0] == "connect":
            self.wifi_up = self.connect_rc == 0
            return self.connect_rc, "failed to connect" if self.connect_rc else "connected"
        if args[0] == "devices":
            rows = "1WMHH0000000Q3  device product:eureka model:Quest_3 device:eureka\n"
            if self.wifi_up:
                rows += "192.168.1.20:5555  device product:eureka model:Quest_3 device:eureka\n"
            return 0, "List of devices attached\n" + rows
        return super().__call__(args)


def _watch_usb(monkeypatch, dev):
    from navig_mobile.commands import quest as cmd

    saved: dict = {}
    monkeypatch.setattr(q, "make_runner", lambda adb, serial=None, timeout=60: dev)
    monkeypatch.setattr(cmd.time, "sleep", lambda s: None)
    monkeypatch.setattr(cmd.config, "set", lambda k, v: saved.__setitem__(k, v))
    monkeypatch.setattr(cmd.config, "get", lambda k, d=None: saved.get(k, d))
    monkeypatch.setattr(cmd, "_saved_tweaks", lambda: None)
    return cmd._watch_once("adb"), saved


def test_watch_reports_wireless_recovery_only_when_it_happened(monkeypatch):
    note, saved = _watch_usb(monkeypatch, _UsbOnlyQuest())
    assert note == "wireless ADB re-enabled on 192.168.1.20:5555"
    assert saved["quest.last_ip"] == "192.168.1.20"


def test_watch_does_not_claim_recovery_when_tcpip_fails(monkeypatch):
    dev = _UsbOnlyQuest(tcpip_rc=1)
    note, saved = _watch_usb(monkeypatch, dev)
    assert "failed" in note and "quest.last_ip" not in saved
    assert not any(c[0] == "connect" for c in dev.calls)


def test_watch_does_not_claim_recovery_when_connect_fails(monkeypatch):
    note, saved = _watch_usb(monkeypatch, _UsbOnlyQuest(connect_rc=1))
    assert "failed" in note and "quest.last_ip" not in saved


def test_startup_dir_follows_the_redirected_known_folder(monkeypatch, tmp_path):
    """A redirected Startup folder must win over the %APPDATA% default path."""
    from navig_mobile.commands import quest as cmd

    redirected = tmp_path / "Redirected Startup"
    monkeypatch.setattr(cmd, "_known_startup", lambda: str(redirected))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert cmd._startup_dir() == redirected

    monkeypatch.setattr(cmd, "_known_startup", lambda: None)
    assert cmd._startup_dir() == (tmp_path / "Roaming" / "Microsoft" / "Windows"
                                  / "Start Menu" / "Programs" / "Startup")


def test_headset_dropping_mid_command_exits_3_without_a_traceback(monkeypatch):
    """`_runner`'s probe passed, then the transport died: a clean exit 3, not a traceback."""
    from navig_mobile.commands import quest as cmd
    from navig_mobile.commands.mobile import mobile_app

    def gone(args):
        return 1, "error: device offline"

    monkeypatch.setattr(cmd, "_runner", lambda serial: (gone, "192.168.1.20:5555"))
    for argv in (["quest", "status"], ["quest", "perf", "--json"]):
        r = CliRunner().invoke(mobile_app, argv)
        assert r.exit_code == 3, (argv, r.output, r.exception)
        assert not isinstance(r.exception, q.QuestOffline)
        assert "stopped responding" in r.output


# ── perf attribution: VrApi lines arrive from several processes at once ─────────

# What the headset actually reported on 2026-10-13 with NO game running: vrshell (3209)
# at 119/120 and the browser (26902) at 80/120, interleaved. Showing those as "the
# game's" frame rate is the bug this section exists for.
TWO_PROC = (
    "10-13 22:46:05.010  3209 10324 I VrApi   : FPS=119/120,Prd=32ms,Fov=2D,"
    "CPU4/GPU=4/4,Temp=38.0C/0.0C\n"
    "10-13 22:46:06.006 26902 10400 I VrApi   : FPS=80/120,Prd=0ms,Fov=2D,"
    "CPU4/GPU=4/4,Temp=38.0C/0.0C\n"
    "not a VrApi line\n"
)


def test_parse_vrapi_keeps_the_logging_pid():
    assert [s.pid for s in q.parse_vrapi(TWO_PROC)] == ["3209", "26902"]
    # a line whose process cannot be identified is dropped, never guessed at
    assert q.parse_vrapi("I/VrApi   ( 3209): FPS=120/120,Fov=2D,CPU4/GPU=4/4") == []


def test_perf_pins_threadtime_so_every_line_carries_a_pid():
    seen: list[list[str]] = []

    def run(args):
        seen.append(args)
        return 0, VRAPI

    samples = q.perf(run, 5)
    assert "threadtime" in seen[0][1]
    assert samples[0].pid == "3209" and samples[0].fps == "120"


def test_process_names_maps_pid_to_package():
    assert q.process_names(FakeQuest(), {"3209", "26902"}) == {
        "3209": "com.oculus.vrshell", "26902": "com.oculus.browser"}
    assert q.process_names(FakeQuest(), set()) == {}
    assert q.short_name("com.beatgames.beatsaber") == "beatsaber"
    assert q.short_name("") == ""


def test_perf_table_names_every_process_and_pins_one_with_app(monkeypatch):
    from navig_mobile.commands import quest as cmd
    from navig_mobile.commands.mobile import mobile_app

    dev = FakeQuest(logcat=TWO_PROC)
    monkeypatch.setattr(cmd, "_runner", lambda serial: (dev, "192.168.1.20:5555"))

    def flat(text: str) -> str:
        return " ".join(text.split())          # rich may wrap; assertions must not care

    r = CliRunner().invoke(mobile_app, ["quest", "perf"])
    out = flat(r.output)
    assert r.exit_code == 0, r.output
    assert "vrshell" in out and "browser" in out     # who logged each row
    assert "--app" in out                            # and how to pin one

    r = CliRunner().invoke(mobile_app, ["quest", "perf", "--app", "browser"])
    out = flat(r.output)
    assert r.exit_code == 0, r.output
    assert "80/120" in out and "119/120" not in out  # only the browser's rows

    r = CliRunner().invoke(mobile_app, ["quest", "perf", "--app", "beatsaber"])
    assert r.exit_code == 0 and "No VrApi samples" in flat(r.output)

    r = CliRunner().invoke(mobile_app, ["quest", "perf", "--json"])
    assert '"app": "com.oculus.vrshell"' in r.output and '"pid": "3209"' in r.output
