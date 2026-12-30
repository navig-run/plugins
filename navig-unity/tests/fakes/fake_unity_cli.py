"""A stand-in for Unity's `unity` CLI. State comes from the JSON file named by FAKE_UNITY_CLI_STATE."""
import json
import os
import sys

with open(os.environ["FAKE_UNITY_CLI_STATE"], encoding="utf-8") as handle:
    state = json.load(handle)
args = [a for a in sys.argv[1:] if not a.startswith("--") or a in ("--installed", "--yes")]
calls = os.environ.get("FAKE_UNITY_CLI_CALLS")
if calls:
    with open(calls, "a", encoding="utf-8") as handle:
        handle.write(" ".join(sys.argv[1:]) + "\n")
if args[:1] == ["install"]:
    sys.exit(state.get("install_exit", 0))
if state.get("garbage"):
    print("not json at all")
    sys.exit(0)
if args[:1] == ["editors"]:
    items = state.get("editors", [])
elif args[:2] == ["auth", "status"]:
    print(json.dumps({"success": bool(state.get("email")), "data": {"loggedIn": bool(state.get("email")), "account": {"email": state.get("email")}}}))
    sys.exit(0)
elif args[:1] == ["license"]:
    items = state.get("licenses", [])
else:
    sys.exit(2)
print(json.dumps({"success": True, "data": {"items": items, "total": len(items)}}))
