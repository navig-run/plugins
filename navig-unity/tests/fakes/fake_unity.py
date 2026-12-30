"""A stand-in for the Unity editor's batch mode. Behaviour comes from FAKE_UNITY_MODE."""
import json
import os
import sys
import time
import zipfile


def arg(name):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None


mode = os.environ.get("FAKE_UNITY_MODE", "ok")
calls = os.environ.get("FAKE_UNITY_CALLS")
if calls:
    with open(calls, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"mode": mode, "argv": sys.argv[1:]}) + "\n")
log = arg("-logFile")
if log:
    os.makedirs(os.path.dirname(log), exist_ok=True)

if "-runTests" in sys.argv:
    total, failed = {"no_tests": (0, 0), "test_fail": (3, 1)}.get(mode, (3, 0))
    cases = "".join(
        f'<test-case fullname="Suite.Case{i}" result="{"Failed" if i < failed else "Passed"}">'
        + ("<failure><message>expected 1 but was 2</message></failure>" if i < failed else "") + "</test-case>"
        for i in range(total))
    if mode != "no_results":
        with open(arg("-testResults"), "w", encoding="utf-8") as handle:
            handle.write(f'<?xml version="1.0"?><test-run total="{total}" passed="{total - failed}" failed="{failed}">{cases}</test-run>')
    sys.exit(2 if failed else 0)

if mode == "hang":
    time.sleep(120)
if mode == "slow":
    time.sleep(float(os.environ.get("FAKE_UNITY_SLEEP", "1")))
if mode == "compile_error":
    with open(log, "w", encoding="utf-8") as handle:
        handle.write("Compiling...\nAssets/Presence/Orb.cs(12,34): error CS1002: ; expected\nScripts have compiler errors.\n")
    sys.exit(1)
if mode == "fail_exit":
    with open(log, "w", encoding="utf-8") as handle:
        handle.write("Aborting batchmode due to failure:\nNo valid Unity Editor license found.\n")
    sys.exit(1)
if mode == "stale_green":
    sys.exit(0)   # exits cleanly without building anything: the old log and APK are still lying around

build_id, output, report = arg("-presenceBuildId"), arg("-presenceOutput"), arg("-presenceReport")
with open(log, "w", encoding="utf-8") as handle:
    handle.write("Build completed with a result of 'Succeeded'\n")
result = {"cancelled": "Cancelled", "build_failed": "Failed"}.get(mode, "Succeeded")
verdict = {"build_id": build_id, "result": result, "message": "user cancelled" if result != "Succeeded" else "",
           "application_id": "wrong.app.id" if mode == "wrong_app" else "run.navig.presence",
           "development": mode != "release_flag", "unity_version": "6000.3.30f1"}
if result == "Succeeded" and mode != "no_output":
    abi = "armeabi-v7a" if mode == "wrong_abi" else "arm64-v8a"
    os.makedirs(os.path.dirname(output), exist_ok=True)
    with zipfile.ZipFile(output, "w") as apk:
        apk.writestr("AndroidManifest.xml", "binary")
        apk.writestr(f"lib/{abi}/libil2cpp.so", "elf")
        apk.writestr("assets/PresenceBuildInfo.json", json.dumps({"build_id": "an-older-build" if mode == "old_id" else build_id}))
        apk.writestr("assets/project.txt", arg("-projectPath"))
with open(report, "w", encoding="utf-8") as handle:
    json.dump(verdict, handle)
sys.exit(0)
