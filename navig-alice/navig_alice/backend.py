"""Where an utterance becomes an action: fixed argv lists, honest fallbacks.

Voice is a remote control for NAVIG, not a shell. Every action is a fixed ``argv`` list
assembled here — the user's words only ever become a single argv element, never a shell
string, and only for a command this module names. ``subprocess`` always runs the list
form (``shell=False`` is the default), so a device called ``; rm -rf /`` is just a device
name that the inventory will not find.

The control plane is ``navig home`` when it is installed. When it is not, the plugin
falls back to the commands that ship on ``main`` — ``navig lights`` and ``navig tv`` —
and otherwise reports exactly what is missing instead of pretending it worked. Nothing
here imports navig-home: the seam is the CLI, so the plugins land independently.

An :class:`Outcome` is structured, not spoken: the handler renders it through
:mod:`navig_alice.speech`, which is why failures are already bilingual there.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from navig_alice.answer import answer_from_payload, needs_clarification, plan_from_answer
from navig_alice.config import Settings
from navig_alice.intents import GENERIC_LIGHT_WORDS, TV_WORDS, clean_device, device_lookup

try:  # NAVIG's canonical windowless-spawn helper; this plugin also runs standalone
    from navig.platform.process import spawn_kwargs
except ImportError:  # pragma: no cover - standalone without navig core
    def spawn_kwargs(**_kwargs: object) -> dict[str, object]:
        return {}

_log = logging.getLogger(__name__)

Runner = Callable[[list[str], float], "CommandResult"]

#: A device phrase is one argv element; keep it bounded.
MAX_DEVICE_CHARS = 120

#: Phrases that mean "the lights in general" rather than one named lamp.
GENERIC_LIGHTS = frozenset(GENERIC_LIGHT_WORDS)


@dataclass
class CommandResult:
    """Outcome of one subprocess call."""

    ok: bool
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
    missing: bool = False
    timed_out: bool = False


@dataclass
class Outcome:
    """A structured result the handler can speak in the request's language.

    ``answer`` carries the core Answer mapping when the NAVIG Reflex answered the
    turn; the handler renders that (one renderer, every surface) and keeps the
    local ``speech`` codes as the fallback.
    """

    ok: bool
    code: str
    params: dict[str, Any] = field(default_factory=dict)
    detail: str = ""
    answer: dict[str, Any] | None = None


def _decode(data: bytes | str | None) -> str:
    if not data:
        return ""
    if isinstance(data, str):
        return data
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def run_navig(args: Sequence[str], timeout: float = 8.0) -> CommandResult:
    """Run ``navig …`` as a list (no shell) and capture its text."""
    argv = [str(item) for item in args]
    try:
        from navig_sdk.host import run_text  # noqa: PLC0415 - lazy, optional standalone
    except ImportError:
        run_text = None
    if run_text is not None:
        try:
            proc = run_text(argv, timeout=timeout)
        except FileNotFoundError:
            return CommandResult(ok=False, returncode=127, missing=True)
        except subprocess.TimeoutExpired:
            return CommandResult(ok=False, returncode=124, timed_out=True)
        return CommandResult(
            ok=proc.returncode == 0,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            returncode=proc.returncode,
        )
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv list, no shell
            argv,
            capture_output=True,
            timeout=timeout,
            check=False,
            **spawn_kwargs(),
        )
    except FileNotFoundError:
        return CommandResult(ok=False, returncode=127, missing=True)
    except subprocess.TimeoutExpired:
        return CommandResult(ok=False, returncode=124, timed_out=True)
    return CommandResult(
        ok=proc.returncode == 0,
        stdout=_decode(proc.stdout),
        stderr=_decode(proc.stderr),
        returncode=proc.returncode,
    )


def one_line(text: object, limit: int = 240) -> str:
    """Collapse whitespace and trim — subprocess output never reaches speech raw."""
    return " ".join(str(text or "").split())[:limit].strip()


def json_payload(result: CommandResult) -> Any:
    """Parse a command's ``--json`` output, tolerating a banner line before it."""
    text = (result.stdout or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith(("{", "[")):
                try:
                    return json.loads(line)
                except ValueError:
                    continue
    return None


def failure_reason(result: CommandResult) -> tuple[str, str]:
    """Why a command failed: a short reason token plus a sanitised detail string."""
    if result.missing:
        return "missing", ""
    if result.timed_out:
        return "timeout", ""
    payload = json_payload(result)
    if isinstance(payload, dict):
        parts: list[str] = []
        for key in ("error", "detail", "hint", "message"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
        if parts:
            return "error", one_line(" — ".join(parts))
    text = (result.stderr or "").strip() or (result.stdout or "").strip()
    if text:
        lines = [one_line(line).lstrip("✗⚠ℹ✓!* ") for line in text.splitlines() if line.strip()]
        joined = one_line(" — ".join(lines[-2:]))
        if "inventory is empty" in joined.lower():
            return "no_inventory", joined
        return "error", joined
    return "error", f"exited with status {result.returncode}"


def devices_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Normalise ``navig home list --json`` (list or ``{"devices": [...]}``) to a list."""
    items: list[Any]
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for key in ("devices", "items", "home"):
            value = payload.get(key)
            if isinstance(value, list):
                items = value
                break
        else:
            items = []
    else:
        items = []
    return [item for item in items if isinstance(item, dict)]


def _failure(code: str, result: CommandResult, **extra: Any) -> Outcome:
    reason, detail = failure_reason(result)
    return Outcome(False, code, {"reason": reason, "detail": detail, **extra}, detail=detail)


def _value_kind(assignment: str) -> tuple[str, str]:
    key, _, raw = str(assignment or "").partition("=")
    kind = "temperature" if key == "temp" else "brightness"
    number = raw.strip() or "0"
    return kind, number


def _home_does_not_own(result: CommandResult) -> bool:
    """True when home failed because the device is not in its inventory (fall back)."""
    reason, detail = failure_reason(result)
    if reason == "no_inventory":
        return True
    low = detail.lower()
    return any(
        marker in low
        for marker in ("no device matches", "no such device", "not found", "inventory is empty")
    )


def _summarize_home_status(payload: Any) -> dict[str, Any]:
    """The primitives a spoken status needs, from ``navig home status --json``."""
    if not isinstance(payload, dict):
        return {}
    params: dict[str, Any] = {}
    devices = payload.get("devices")
    entries = [entry for entry in devices if isinstance(entry, dict)] \
        if isinstance(devices, list) else []
    if isinstance(devices, list):
        params["devices"] = len(entries)
        responding = sum(1 for entry in entries if _entry_reachable(entry))
        params["responding"] = responding
    for kind in ("vacuum", "climate"):
        entry = next(
            (item for item in entries if str(item.get("kind", "")).lower() == kind), None
        )
        if entry is None:
            continue
        state = entry.get("state") if isinstance(entry.get("state"), dict) else {}
        label = state.get("status") or state.get("state") or state.get("mode")
        if isinstance(label, str) and label.strip() and label.strip() != "unknown":
            params[kind] = one_line(label, 40)
    return params


def _entry_reachable(entry: dict[str, Any]) -> bool:
    if entry.get("ok") is True:
        return True
    if entry.get("ok") is False:
        return False
    for key in ("reachable", "online", "available"):
        value = entry.get(key)
        if isinstance(value, bool):
            return value
    state = entry.get("state")
    if isinstance(state, dict):
        online = state.get("online")
        return online if isinstance(online, bool) else bool(state)
    text = str(state or "").strip().lower()
    return bool(text) and text not in {"offline", "unreachable", "unavailable", "unknown"}


def _provider_lists(payload: Any) -> dict[str, Any]:
    """``{ready: [...], missing: [...]}`` from the two shapes lights/home emit."""
    ready: list[str] = []
    missing: list[str] = []
    if not isinstance(payload, dict):
        return {"ready": ready, "missing": missing}
    providers = payload.get("providers")
    if isinstance(providers, dict):
        for name, value in providers.items():
            (ready if value else missing).append(str(name))
    elif isinstance(providers, list):
        for entry in providers:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("provider") or entry.get("name") or "")
            if not name:
                continue
            (ready if entry.get("ready") else missing).append(name)
    return {"ready": ready, "missing": missing}


def _error_text(result: CommandResult) -> tuple[str, str]:
    return failure_reason(result)


class Backend:
    """Dispatches safe actions through the ``navig`` CLI."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        runner: Runner | None = None,
        availability: Callable[[str], bool] | None = None,
    ) -> None:
        self.settings = settings or Settings.load()
        self._runner: Runner = runner or run_navig
        self._availability_probe = availability
        self._available: dict[str, bool] = {}
        self.navig = shutil.which(self.settings.navig_bin) or self.settings.navig_bin
        self._navig_present = shutil.which(self.settings.navig_bin) is not None

    # ── plumbing ────────────────────────────────────────────────────────────

    def available(self, verb: str) -> bool:
        """Is ``navig <verb>`` installed? Cached — a voice turn must stay fast."""
        if self._availability_probe is not None:
            return bool(self._availability_probe(verb))
        if verb in self._available:
            return self._available[verb]
        if not self._navig_present:
            self._available[verb] = False
            return False
        result = self._runner([self.navig, verb, "--help"], min(5.0, self.settings.timeout))
        found = result.ok and not result.missing
        self._available[verb] = found
        return found

    def run(self, argv: Sequence[str], timeout: float | None = None) -> CommandResult:
        return self._runner(
            [self.navig, *argv],
            self.settings.timeout if timeout is None else timeout,
        )

    def _missing_plugin(self, command: str) -> Outcome:
        return Outcome(False, "no_home", {"command": command})

    # ── NAVIG Reflex ─────────────────────────────────────────────────────────

    def route(self, utterance: str) -> dict[str, Any] | None:
        """Ask the core NAVIG Reflex for one Answer, or ``None`` to use the old path.

        Contract: ``navig ask "<text>" --plan --json`` names the tool and returns a
        plan + ``commit_token``; a **non-destructive** plan is then committed with
        ``navig ask "<text>" --commit <token> --json`` (exactly once; a replay
        returns the stored Answer). QUESTION stays a required positional on
        ``navig ask``, so the original utterance is always sent with the token — a
        token-only commit would fail and this surface would speak the plan instead.
        A destructive plan is returned as-is — this surface can speak the
        confirmation, never confirm silently.

        ``None`` means "no core router, no match, or a pre-Reflex CLI": every caller
        then runs its existing fixed dispatch, so nothing dead-ends. A **clarifying
        question** (``data.needs_slot`` + candidate ``suggestions``, no plan/tool) is
        a successful Answer, not a decline: it is returned so the surface speaks it
        and offers the candidates as buttons.
        """
        text = one_line(utterance, 200)
        if not text or not self.available("ask"):
            return None
        planned = self.run(["ask", text, "--plan", "--profile", "fast", "--json"])
        answer = answer_from_payload(json_payload(planned))
        if answer is None:
            return None
        plan = plan_from_answer(answer) or {}
        if not str(plan.get("tool") or ""):
            # "Which one do you mean for home.on? desk-lamp; govee-lamp" — answer it.
            return answer if needs_clarification(answer) else None
        if plan.get("destructive"):
            return answer
        token = str(plan.get("token") or "")
        if not token:
            return answer  # a read-only tool: the plan already carries the answer
        committed = self.run(["ask", text, "--commit", token, "--json"])
        return answer_from_payload(json_payload(committed)) or answer

    def _outcome_from_answer(self, answer: dict[str, Any], code: str) -> Outcome:
        """An :class:`Outcome` that carries the Answer for the handler to render."""
        ok = bool(answer.get("ok", True))
        detail = one_line(answer.get("display_text") or answer.get("speech") or "")
        return Outcome(ok, code, {"via": "router"}, detail=detail, answer=answer)

    # ── devices ─────────────────────────────────────────────────────────────

    def device(self, action: str, device: str) -> Outcome:
        """Turn one device on/off/toggle: router → home → lights → tv."""
        if not self._navig_present:
            return Outcome(False, "no_navig")
        name = one_line(device, MAX_DEVICE_CHARS)
        target = device_lookup(name) or ""
        generic = clean_device(name) in GENERIC_LIGHTS
        tv_target = self._is_tv(name)
        if action not in ("on", "off", "toggle"):
            return Outcome(False, "device_failed",
                           {"action": action, "device": name, "reason": "error",
                            "detail": f"unknown action {action}"})
        routed = self.route(f"turn {action} the {name}")
        if routed is not None:
            return self._outcome_from_answer(routed, f"device_{action}")
        if tv_target and action in ("on", "off") and self.available("tv"):
            outcome = self._tv_power(action)
            if outcome is not None:
                return outcome
        if self.available("home"):
            result = self.run(["home", action, target, "--json"])
            if result.ok:
                return Outcome(True, f"device_{action}", {"action": action, "device": name})
            if not result.missing and not (generic or tv_target) and not _home_does_not_own(
                result
            ):
                return _failure("device_failed", result, action=action, device=name,
                                command=f"navig home {action} {target}")
        if action in ("on", "off") and self.available("lights"):
            argv = ["lights", action, *(["--all"] if generic else [target]), "--json"]
            result = self.run(argv)
            if result.ok:
                return Outcome(True, f"device_{action}", {"action": action, "device": name})
            if not result.missing and not tv_target:
                return _failure("device_failed", result, action=action, device=name,
                                command="navig " + " ".join(argv))
        if action in ("on", "off") and (tv_target or not name) and self.available("tv"):
            outcome = self._tv_power(action)
            if outcome is not None:
                return outcome
        if self.available("home"):
            return Outcome(False, "device_failed",
                           {"action": action, "device": name,
                            "reason": "error", "detail": "",
                            "command": f"navig home {action} {target or '<device>'}"})
        if self.available("lights") or self.available("tv"):
            return Outcome(False, "device_failed",
                           {"action": action, "device": name,
                            "reason": "error", "detail": "provider did not understand the device",
                            "command": f"navig home {action} {target or '<device>'}"})
        return self._missing_plugin(f"navig home {action} {target or '<device>'}")

    def _is_tv(self, name: str) -> bool:
        phrase = clean_device(name)
        if not phrase:
            return False
        if phrase in TV_WORDS:
            return True
        return "tv" in phrase.split()

    def _tv_power(self, action: str) -> Outcome | None:
        if action not in ("on", "off"):
            return None
        status = self.run(["tv", "status", "--json"])
        payload = json_payload(status)
        awake: bool | None = None
        if isinstance(payload, dict) and isinstance(payload.get("tv"), dict):
            value = payload["tv"].get("awake")
            awake = bool(value) if isinstance(value, bool) else None
        if action == "on":
            if awake is True:
                return Outcome(True, "already_on", {"action": "on", "device": "телевизор"})
            result = self.run(["tv", "power", "--on", "--json"])
            if result.ok:
                return Outcome(True, "tv_on", {"action": "on"})
            return _failure("device_failed", result, action="on", device="телевизор",
                            command="navig tv power --on")
        if awake is False:
            return Outcome(True, "already_off", {"action": "off", "device": "телевизор"})
        result = self.run(["tv", "power", "--json"])
        if result.ok:
            return Outcome(True, "tv_off", {"action": "off"})
        return _failure("device_failed", result, action="off", device="телевизор",
                        command="navig tv power")

    def set_value(self, device: str, assignment: str) -> Outcome:
        """Set ``brightness=<n>`` or ``temp=<kelvin>`` on one device."""
        if not self._navig_present:
            return Outcome(False, "no_navig")
        name = one_line(device, MAX_DEVICE_CHARS)
        target = device_lookup(name) or name
        kind, number = _value_kind(assignment)
        if kind == "brightness":
            utterance = f"set the {name} brightness to {number} percent"
        else:
            utterance = f"set the {name} colour temperature to {number} kelvin"
        routed = self.route(utterance)
        if routed is not None:
            return self._outcome_from_answer(routed, "value_set")
        if self.available("home"):
            result = self.run(["home", "set", target, assignment, "--json"])
            if result.ok:
                return Outcome(True, "value_set",
                               {"device": name, "kind": kind, "number": number})
            if not result.missing and not _home_does_not_own(result):
                return _failure("value_failed", result, device=name, kind=kind,
                                command=f"navig home set {target} {assignment}")
        if self.available("lights"):
            argv = (
                ["lights", "brightness", number, target, "--json"]
                if kind == "brightness"
                else ["lights", "temp", number, target, "--json"]
            )
            result = self.run(argv)
            if result.ok:
                return Outcome(True, "value_set",
                               {"device": name, "kind": kind, "number": number})
            if not result.missing:
                return _failure("value_failed", result, device=name, kind=kind,
                                command="navig " + " ".join(argv))
        if self.available("home"):
            return Outcome(False, "value_failed",
                           {"device": name, "kind": kind, "reason": "error", "detail": "",
                            "command": f"navig home set {target} {assignment}"})
        return self._missing_plugin(f"navig home set {target} {assignment}")

    # ── vacuum ──────────────────────────────────────────────────────────────

    def vacuum(self, action: str, device: str = "") -> Outcome:
        if not self._navig_present:
            return Outcome(False, "no_navig")
        routed = self.route(
            f"{action} the vacuum" + (f" {one_line(device, MAX_DEVICE_CHARS)}" if one_line(device) else "")
        )
        if routed is not None:
            return self._outcome_from_answer(routed, "vacuum")
        if not self.available("home"):
            return self._missing_plugin("navig home vacuum")
        target = device_lookup(device) if one_line(device) else self._find_vacuum()
        if not target:
            return Outcome(False, "vacuum_missing")
        result = self.run(["home", "vacuum", target, action, "--json"])
        if result.ok:
            return Outcome(True, "vacuum", {"action": action, "device": target})
        return _failure("vacuum_failed", result, action=action, device=target,
                        command=f"navig home vacuum {target} {action}")

    def _find_vacuum(self) -> str:
        for entry in self.inventory():
            if str(entry.get("kind", "")).strip().lower() == "vacuum":
                return one_line(entry.get("id") or entry.get("name") or "", MAX_DEVICE_CHARS)
        return ""

    def inventory(self) -> list[dict[str, Any]]:
        """The home inventory, when ``navig home list --json`` can provide it."""
        if not self.available("home"):
            return []
        result = self.run(["home", "list", "--json"])
        if not result.ok:
            return []
        return devices_from_payload(json_payload(result))

    # ── status / brief / whitelisted asks ───────────────────────────────────

    def status(self) -> Outcome:
        routed = self.route("home status")
        if routed is not None:
            return self._outcome_from_answer(routed, "status_home")
        if self.available("home"):
            result = self.run(["home", "status", "--json"])
            if result.ok:
                params = _summarize_home_status(json_payload(result))
                if params:
                    if params.get("devices") == 0:
                        # A real answer, but "0 devices" is not actionable on its own.
                        return Outcome(False, "devices_empty")
                    return Outcome(True, "status_home", params)
            elif not result.missing:
                reason, detail = _error_text(result)
                return Outcome(False, "status_none", {"reason": reason, "detail": detail})
        if self.available("lights"):
            result = self.run(["lights", "status", "--json"])
            if result.ok:
                params = _provider_lists(json_payload(result))
                if params["ready"] or params["missing"]:
                    return Outcome(True, "lights", params)
            elif not result.missing:
                return Outcome(False, "status_none", {"reason": "error",
                                                      "detail": _error_text(result)[1]})
        if self.available("tv"):
            result = self.run(["tv", "status", "--json"])
            if result.ok:
                params = self._tv_params(json_payload(result))
                if params:
                    return Outcome(True, "tv", params)
        return Outcome(False, "status_none")

    def _tv_params(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {}
        tv = payload.get("tv")
        if not isinstance(tv, dict) or not tv:
            return {}
        params: dict[str, Any] = {
            "on": tv.get("awake") is True,
            "model": one_line(tv.get("model") or "TV", 40),
        }
        if params["on"]:
            app = one_line(tv.get("current_app") or "", 60)
            if app:
                params["app"] = app
        return params

    def brief(self) -> Outcome:
        if not self.available("brief"):
            return Outcome(False, "brief_missing")
        result = self.run(["brief"])
        text = one_line(result.stdout, 500)
        if result.ok and text:
            return Outcome(True, "brief", {"text": text})
        return Outcome(False, "brief_missing")

    def ask(self, action: str) -> Outcome:
        """Run one of the fixed, read-only Ask actions. Anything else is refused."""
        if action == "status":
            return self.status()
        if action == "lights":
            return self._ask_lights()
        if action == "tv":
            return self._ask_tv()
        if action == "devices":
            return self._ask_devices()
        if action == "scan":
            return self._ask_scan()
        if action == "providers":
            return self._ask_providers()
        return Outcome(False, "ask_refused")

    def _ask_lights(self) -> Outcome:
        if not self.available("lights"):
            return Outcome(False, "no_lights", {"command": "navig lights status"})
        result = self.run(["lights", "status", "--json"])
        if result.ok:
            params = _provider_lists(json_payload(result))
            if params["ready"] or params["missing"]:
                return Outcome(True, "lights", params)
        return _failure("status_none", result)

    def _ask_tv(self) -> Outcome:
        if not self.available("tv"):
            return Outcome(False, "no_tv", {"command": "navig tv status"})
        result = self.run(["tv", "status", "--json"])
        if result.ok:
            params = self._tv_params(json_payload(result))
            if params:
                return Outcome(True, "tv", params)
        return _failure("status_none", result)

    def _ask_devices(self) -> Outcome:
        if not self.available("home"):
            return Outcome(False, "no_home", {"command": "navig home list"})
        entries = self.inventory()
        if not entries:
            return Outcome(False, "devices_empty")
        names = [one_line(entry.get("name") or entry.get("id") or "", 60) for entry in entries]
        names = [name for name in names if name]
        shown = names[:8]
        return Outcome(
            True,
            "devices",
            {"count": len(names), "names": shown, "more": max(0, len(names) - len(shown))},
        )

    def _ask_scan(self) -> Outcome:
        if not self.available("home"):
            return Outcome(False, "no_home", {"command": "navig home scan"})
        result = self.run(["home", "scan", "--json"])
        if result.ok:
            payload = json_payload(result)
            hosts = payload.get("hosts") if isinstance(payload, dict) else None
            candidates = payload.get("iot_candidates") if isinstance(payload, dict) else None
            if not isinstance(candidates, int):
                candidates = sum(
                    1
                    for host in hosts or []
                    if isinstance(host, dict) and str(host.get("kind", "other")).lower() != "other"
                )
            return Outcome(
                True,
                "scan",
                {"hosts": len(hosts) if isinstance(hosts, list) else 0,
                 "candidates": candidates},
            )
        return _failure("command_failed", result, command="navig home scan")

    def _ask_providers(self) -> Outcome:
        if not self.available("home"):
            return Outcome(False, "no_home", {"command": "navig home providers"})
        result = self.run(["home", "providers", "--json"])
        if result.ok:
            params = _provider_lists(json_payload(result))
            if params["ready"] or params["missing"]:
                return Outcome(True, "providers", params)
            return Outcome(False, "providers", params)
        return _failure("command_failed", result, command="navig home providers")
