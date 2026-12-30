"""A stand-in for adb. State lives in the JSON file named by FAKE_ADB_STATE."""
import json
import os
import sys

state_path = os.environ["FAKE_ADB_STATE"]
with open(state_path, encoding="utf-8") as handle:
    state = json.load(handle)
args = sys.argv[1:]
with open(os.environ["FAKE_ADB_CALLS"], "a", encoding="utf-8") as handle:
    handle.write(" ".join(args) + "\n")


def save():
    with open(state_path, "w", encoding="utf-8") as out:
        json.dump(state, out)


if args[:1] == ["devices"]:
    print("List of devices attached")
    if state.get("list_empty", 0) > 0:
        state["list_empty"] -= 1   # the adb server was just restarted and has not found the device yet
        save()
        sys.exit(0)
    for line in state["devices"]:
        print(line)
    sys.exit(0)

assert args[0] == "-s", "every device call must be scoped by serial: " + " ".join(args)
serial, rest = args[1], args[2:]
if not any(line.split()[0] == serial and line.split()[1] == "device" for line in state["devices"]):
    print(f"adb: device '{serial}' not found")
    sys.exit(1)
PKG = "run.navig.presence"
if rest[0] == "wait-for-device":
    sys.exit(0)
if rest[0] == "install":
    if state.get("install_drops", 0) > 0:
        state["install_drops"] -= 1   # the connection dropped: adb says nothing useful
        save()
        print("Performing Streamed Install")
        sys.exit(1)
    print(state.get("install", "Success"))
    sys.exit(0 if state.get("install", "Success") == "Success" else 1)
if rest[:2] == ["logcat", "-c"]:
    sys.exit(0)
if rest[0] == "logcat":
    nonce = "0000stale0000" if state.get("stale_nonce") else state.get("nonce", "")
    for name in state.get("milestones", []):
        event = {"nonce": nonce, "name": name, "ok": name not in state.get("not_ok", []), "build_id": state.get("build_id")}
        if name in state.get("not_ok", []):
            event.update(blocked=True, detail="microphone permission was not granted", hint="grant it in the headset")
        print("I/NavigPresence( 4242): PRESENCE_MILESTONE " + json.dumps(event))
    print("I/NavigPresence( 4242): link Authorization: Bearer abcdefghij1234567890")
    if state.get("fatal"):
        print("E/AndroidRuntime( 4242): FATAL EXCEPTION: main\nE/AndroidRuntime( 4242): java.lang.IllegalStateException: boom")
    sys.exit(0)
if rest[:3] == ["shell", "cmd", "package"]:
    print("priority=0 preferredOrder=0 match=0x108000\n" + PKG + "/com.unity3d.player.UnityPlayerGameActivity")
    sys.exit(0)
if rest[:3] == ["shell", "am", "start"]:
    state["nonce"] = rest[rest.index("presence_nonce") + 1]
    save()
    print("Starting: Intent { cmp=" + rest[rest.index("-n") + 1] + " }")
    sys.exit(0)
if rest[:3] == ["shell", "am", "force-stop"]:
    sys.exit(0)
if rest[:2] == ["shell", "pidof"]:
    print(state.get("pid", "4242"))
    sys.exit(0)
if rest[:2] == ["shell", "dumpsys"]:
    print("mWakefulness=" + ("Awake" if state.get("awake", True) else "Asleep"))
    sys.exit(0)
print("unexpected adb call: " + " ".join(args))
sys.exit(2)
