"""adb: device selection, in-place install, launch, and the nonce-checked smoke test."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from .core import Context, HarnessError, Report, redact, run, tool_command

MILESTONE = re.compile(r"PRESENCE_MILESTONE (\{.*\})")
FATAL = re.compile(r"FATAL EXCEPTION|Fatal signal|\bSIGSEGV\b|\bSIGABRT\b|AndroidRuntime.*Process: |Unity.*: Crash|UnityPlayer.*died")


def adb(ctx: Context) -> list[str]:
    return tool_command(ctx, "PRESENCE_ADB_CMD", ["adb"])


def adb_run(ctx: Context, serial: str | None, *args: str, timeout: float | None = None):
    argv = adb(ctx) + (["-s", serial] if serial else []) + list(args)   # every device call is scoped by serial
    return run(argv, timeout=timeout or ctx.timeout("adb"), env=ctx.env)


def list_devices(ctx: Context) -> list[dict[str, Any]]:
    res = adb_run(ctx, None, "devices", "-l")
    if res.code == 127:
        raise HarnessError("adb is not installed", "install Android platform-tools (winget install Google.PlatformTools)", status="blocked")
    if res.code != 0:
        raise HarnessError(f"adb devices failed: {res.output.strip()[:200]}", "run: adb kill-server, then reconnect the cable")
    devices = []
    for line in res.output.splitlines():
        parts = line.split()
        if len(parts) < 2 or line.startswith("List of") or line.startswith("*"):
            continue
        info = dict(part.split(":", 1) for part in parts[2:] if ":" in part)
        product, model = info.get("product", ""), info.get("model", "")
        devices.append({
            "serial": parts[0], "state": parts[1], "model": model, "product": product,
            "is_quest": product in ctx.config["quest_products"] or "quest" in model.lower(),
        })
    return devices


def describe(device: dict[str, Any]) -> str:
    kind = "Quest" if device["is_quest"] else "not a Quest"
    return f"{device['serial']}  {device['state']:<12} {device['model'] or '?'} ({kind})"


def select_device(ctx: Context, serial: str | None, devices: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The one authorised Quest to deploy to. Explicit --serial, else the remembered choice, else the
    only authorised Quest attached. Anything ambiguous is an error, never a guess."""
    devices = list_devices(ctx) if devices is None else devices
    wanted = serial or ctx.local().get("serial")
    if wanted:
        match = next((d for d in devices if d["serial"] == wanted), None)
        origin = "--serial" if serial else "the remembered device"
        if match is None:
            raise HarnessError(f"{origin} {wanted} is not connected",
                               "connect the headset over USB and put it on; attached now: " + (", ".join(d["serial"] for d in devices) or "none"),
                               status="blocked")
        return _usable(match)
    quests = [d for d in devices if d["is_quest"]]
    if not quests:
        others = f" ({len(devices)} other Android device(s) attached, ignored)" if devices else ""
        raise HarnessError("no Quest headset is connected" + others,
                           "connect the Quest 3 over USB, enable developer mode, and accept the USB debugging prompt inside the headset",
                           status="blocked")
    if len(quests) > 1:
        raise HarnessError("more than one Quest is connected: " + ", ".join(d["serial"] for d in quests),
                           "choose one: navig unity devices --select <serial>", status="blocked")
    return _usable(quests[0])


def _usable(device: dict[str, Any]) -> dict[str, Any]:
    if device["state"] == "unauthorized":
        raise HarnessError(f"{device['serial']} has not authorised this computer",
                           "put the headset on and accept 'Allow USB debugging' (tick 'Always allow')", status="blocked")
    if device["state"] != "device":
        raise HarnessError(f"{device['serial']} is {device['state']}", "reconnect the cable or restart the headset", status="blocked")
    if not device["is_quest"]:
        raise HarnessError(f"{device['serial']} ({device['model'] or 'unknown'}) is not a Quest headset",
                           "Presence is only deployed to a Quest; pick the headset's serial", status="blocked")
    return device


def install(ctx: Context, report: Report, device: dict[str, Any], apk: dict[str, Any]) -> bool:
    """In-place update that keeps the app's saves. Never uninstalls and never wipes data."""
    # A Unity build starts its own adb, which can restart the adb server. An install issued right
    # afterwards then loses its connection for no reason of its own, so an unexplained failure is
    # retried after the device is back. Explained failures (signing, storage) are never retried.
    explained = ("INSTALL_FAILED", "signatures do not match")
    for attempt in range(3):
        res = adb_run(ctx, device["serial"], "install", "-r", apk["path"], timeout=ctx.timeout("adb") * 3)
        text = res.output
        if (res.code == 0 and "Success" in text) or any(marker in text for marker in explained):
            break
        if attempt < 2:
            adb_run(ctx, device["serial"], "wait-for-device", timeout=30)
    if res.code == 0 and "Success" in text:
        report.step("install", "passed", res.seconds, f"{Path(apk['path']).name} -> {device['serial']} (data kept)")
        return True
    if "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in text or "signatures do not match" in text:
        report.step("install", "blocked", res.seconds, "the installed app was signed with a different key",
                    "nothing was removed. Updating would need an uninstall, which deletes the saved worlds on the headset: "
                    "export them first, then uninstall by hand if you accept that")
        return False
    if "INSTALL_FAILED_INSUFFICIENT_STORAGE" in text:
        report.step("install", "blocked", res.seconds, "the headset is out of storage", "free space on the headset and run again")
        return False
    if res.timed_out or "device offline" in text or "not found" in text or "no devices" in text:
        report.step("install", "blocked", res.seconds, "the headset disconnected during install",
                    "the verified APK is kept; reconnect the same headset and it will be deployed")
        return False
    report.step("install", "failed", res.seconds,
                "after 3 attempts: " + (" | ".join(line.strip() for line in text.strip().splitlines()[-4:]) or f"adb exited with {res.code}"),
                "check the cable, then run: navig unity run")
    return False


def resolve_activity(ctx: Context, serial: str) -> str:
    package = ctx.config["application_id"]
    res = adb_run(ctx, serial, "shell", "cmd", "package", "resolve-activity", "--brief", package)
    for line in reversed(res.output.splitlines()):
        line = line.strip()
        if line.startswith(package + "/"):
            return line
    raise HarnessError(f"{package} has no launchable activity on the device", "the app is not installed or its manifest has no launcher intent")


def launch_and_smoke(ctx: Context, report: Report, device: dict[str, Any], apk: dict[str, Any]) -> str:
    """Launches with a fresh nonce and reads back the app's own startup milestones.
    Returns passed, partial, blocked or failed. A sleeping headset is never reported as success."""
    serial, package, tag = device["serial"], ctx.config["application_id"], ctx.config["log_tag"]
    nonce = os.urandom(8).hex()
    started = time.monotonic()
    try:
        activity = resolve_activity(ctx, serial)
    except HarnessError as exc:
        report.step("launch", "failed", time.monotonic() - started, str(exc), exc.hint)
        return "failed"
    adb_run(ctx, serial, "logcat", "-c")
    adb_run(ctx, serial, "shell", "am", "force-stop", package)   # stops only this app; its data is untouched
    res = adb_run(ctx, serial, "shell", "am", "start", "-n", activity, "--es", "presence_nonce", nonce)
    if res.code != 0 or "Error" in res.output:
        report.step("launch", "failed", res.seconds, res.output.strip()[-300:])
        return "failed"
    report.step("launch", "passed", time.monotonic() - started, activity)

    smoke = ctx.config["smoke"]
    required, on_device = list(smoke["milestones"]), list(smoke["device_milestones"])
    deadline = time.monotonic() + ctx.timeout("smoke")
    seen: dict[str, dict[str, Any]] = {}
    fatal, log_text, stable_since, pid = None, "", None, None
    started = time.monotonic()
    while time.monotonic() < deadline:
        dump = adb_run(ctx, serial, "logcat", "-d", "-v", "brief", f"{tag}:V", "Unity:E", "AndroidRuntime:E", "DEBUG:E", "*:S")
        if dump.timed_out or dump.code != 0:
            report.step("smoke", "blocked", time.monotonic() - started, "the headset stopped answering", "reconnect it and run smoke again")
            return "blocked"
        log_text = dump.output
        for match in MILESTONE.finditer(log_text):
            try:
                event = json.loads(match.group(1))
            except ValueError:
                continue
            if event.get("nonce") == nonce:   # milestones of an earlier launch are ignored
                seen[str(event.get("name"))] = event
        hit = FATAL.search(log_text)
        if hit:
            fatal = log_text[hit.start():hit.start() + 600]
            break
        pid = adb_run(ctx, serial, "shell", "pidof", package).output.strip()
        if all(name in seen for name in required):
            if not pid:
                fatal = "the app process exited after starting"
                break
            stable_since = stable_since or time.monotonic()
            done = all(name in seen for name in on_device)
            if time.monotonic() - stable_since >= smoke["stable_s"] and (done or time.monotonic() - stable_since >= smoke["stable_s"] * 2):
                break
        time.sleep(1.0 if not ctx.env.get("PRESENCE_FAST_POLL") else 0.01)

    log_file = report.log_path("logcat.txt")
    log_file.write_text(redact(log_text), encoding="utf-8")   # app-scoped tags only, redacted
    seconds = time.monotonic() - started
    report.data["smoke"] = {"nonce": nonce, "milestones": sorted(seen), "pid": pid or None}

    if fatal:
        report.step("smoke", "failed", seconds, "fatal error: " + fatal.strip().splitlines()[0], "the stack trace is in logcat.txt", log_file)
        return "failed"
    missing = [name for name in required if name not in seen]
    if missing:
        if not seen and _awake(ctx, serial) is False:
            # A sleeping headset pauses the app before it can say anything. That is not a failure of the build.
            report.step("smoke", "blocked", seconds, "the headset is asleep, so the app is paused and cannot report in",
                        "put the headset on (or cover the proximity sensor) and run: navig unity smoke", log_file)
            return "blocked"
        hint = "the app never reported in; check that this build includes the startup milestones"
        if not seen and not pid:
            hint = "the app is not running: it may have been closed by the system before it started"
        report.step("smoke", "failed", seconds, f"no '{missing[0]}' milestone for this launch within {ctx.timeout('smoke')} s", hint, log_file)
        return "failed"
    failed = [name for name, event in seen.items() if event.get("ok") is False]
    if failed:
        event = seen[failed[0]]
        blocked = event.get("blocked")
        report.step("smoke", "blocked" if blocked else "failed", seconds, f"{failed[0]}: {event.get('detail') or 'reported not ok'}",
                    str(event.get("hint") or ""), log_file)
        return "blocked" if blocked else "failed"
    boot = seen.get("boot", {})
    if boot.get("build_id") and apk.get("build_id") and boot["build_id"] != apk["build_id"]:
        report.step("smoke", "failed", seconds, f"the running app is build {boot['build_id']}, not the one just installed ({apk['build_id']})", "", log_file)
        return "failed"
    absent = [name for name in on_device if name not in seen]
    if absent:
        awake = _awake(ctx, serial)
        why = "the headset is asleep or not being worn" if awake is False else "XR did not start"
        report.step("smoke", "partial", seconds, f"the app runs and loaded its world, but {why} (no '{absent[0]}')",
                    "put the headset on (or cover the proximity sensor) and run: navig unity smoke", log_file)
        return "partial"
    report.step("smoke", "passed", seconds, "milestones: " + ", ".join(sorted(seen)), log=log_file)
    return "passed"


def _awake(ctx: Context, serial: str) -> bool | None:
    out = adb_run(ctx, serial, "shell", "dumpsys", "power").output
    match = re.search(r"mWakefulness=(\w+)", out)
    return None if not match else match.group(1) == "Awake"
