"""Where an utterance becomes an action: fixed argv lists, honest fallbacks.

Voice is a remote control for NAVIG, not a shell. Every action is a fixed
``argv`` list assembled here — the user's words only ever become a single argv
element, never a shell string, and only for a command this module names.
``subprocess`` runs the list form with ``shell=False`` (the default).

The control plane is ``navig home`` when it is installed. When it is not, the
plugin falls back to the commands that already ship on ``main`` — ``navig lights``
and ``navig tv`` — and says exactly what is missing instead of pretending it
worked. Nothing here imports nav-home: the seam is the CLI, so the two plugins
can land independently.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from navig_alexa.answer import answer_from_payload, needs_clarification, plan_from_answer
from navig_alexa.config import Settings

try:  # NAVIG's canonical windowless-spawn helper; this plugin also runs standalone
    from navig.platform.process import spawn_kwargs
except ImportError:  # pragma: no cover - standalone without navig core
    def spawn_kwargs(**_kwargs: object) -> dict[str, object]:
        return {}

_log = logging.getLogger(__name__)

Runner = Callable[[list[str], float], "CommandResult"]

#: Room names are only ever passed as one --room argument; keep the argv bounded.
MAX_ROOM_CHARS = 60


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
    """What the skill says (and cards) after a dispatch attempt.

    ``answer`` carries the core Answer mapping when the NAVIG Reflex answered the
    turn; the handler renders that (one renderer, every surface) instead of
    rebuilding speech/cards from ``speech``/``detail``/``title``.
    """

    ok: bool
    speech: str
    detail: str = ""
    title: str = "NAVIG"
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
    argv = list(args)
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


def one_line(text: str, limit: int = 240) -> str:
    """Collapse whitespace and trim — subprocess output never reaches speech raw."""
    return " ".join(str(text).split())[:limit].strip()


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


def failure_detail(result: CommandResult, command: str) -> str:
    """A short, honest reason for speech/cards — never secrets, never a traceback."""
    if result.missing:
        return f"{command} is not installed."
    if result.timed_out:
        return f"{command} timed out."
    payload = json_payload(result)
    if isinstance(payload, dict):
        parts: list[str] = []
        for key in ("error", "detail", "hint", "message"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
        if parts:
            return one_line(" — ".join(parts))
    text = (result.stderr or "").strip() or (result.stdout or "").strip()
    if text:
        lines = [one_line(line).lstrip("✗⚠ℹ✓!* ") for line in text.splitlines() if line.strip()]
        if lines:
            return one_line(" — ".join(lines[-2:]))
    return f"{one_line(command)} exited with status {result.returncode}."


def _summary_for_providers(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    providers = payload.get("providers")
    if not isinstance(providers, dict):
        return ""
    ready = [str(name) for name, ok in providers.items() if ok]
    missing = [str(name) for name, ok in providers.items() if not ok]
    if ready:
        text = "Ready: " + ", ".join(sorted(ready)) + "."
        if missing:
            text += " Not configured: " + ", ".join(sorted(missing)) + "."
        return text
    return "No provider is configured yet."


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

    # ── plumbing ────────────────────────────────────────────────────────────

    def available(self, verb: str) -> bool:
        """Is ``navig <verb>`` installed? Cached — a voice turn must stay fast."""
        if self._availability_probe is not None:
            return bool(self._availability_probe(verb))
        if verb in self._available:
            return self._available[verb]
        result = self._runner([self.navig, verb, "--help"], min(5.0, self.settings.timeout))
        found = result.ok and not result.missing
        self._available[verb] = found
        return found

    def run(self, argv: Sequence[str], timeout: float | None = None) -> CommandResult:
        return self._runner(
            [self.navig, *argv],
            self.settings.timeout if timeout is None else timeout,
        )

    # ── NAVIG Reflex ─────────────────────────────────────────────────────────

    def route(self, utterance: str) -> dict[str, Any] | None:
        """Ask the core NAVIG Reflex for one Answer, or ``None`` to use the old path.

        Contract: ``navig ask "<text>" --plan --json`` names the tool and returns
        a plan + ``commit_token``; a **non-destructive** plan is then committed
        with ``navig ask "<text>" --commit <token> --json`` (exactly once; a replay
        returns the stored Answer). QUESTION stays a required positional on
        ``navig ask``, so the original utterance is always sent with the token — a
        token-only commit would fail and this surface would speak the plan instead.
        A destructive plan is returned as-is: this surface can only speak the
        confirmation, never confirm silently.

        ``None`` means "no core router, no match, or a pre-Reflex CLI" — every caller
        then runs its existing fixed dispatch, so nothing dead-ends. A **clarifying
        question** (``data.needs_slot`` + candidate ``suggestions``, no plan/tool) is
        a successful Answer, not a decline: it is returned so the surface speaks it.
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

    def _outcome_from_answer(self, answer: dict[str, Any]) -> Outcome:
        """An :class:`Outcome` that carries the Answer for the handler to render."""
        ok = bool(answer.get("ok", True))
        detail = one_line(answer.get("display_text") or answer.get("speech") or "")
        return Outcome(
            ok,
            detail or ("Okay." if ok else "I couldn't do that."),
            detail=detail,
            answer=answer,
        )

    def _failure(self, command: str, description: str, result: CommandResult) -> Outcome:
        detail = failure_detail(result, command)
        return Outcome(False, f"I couldn't {description}. {detail}", detail=detail)

    # ── devices ─────────────────────────────────────────────────────────────

    def device(self, action: str, device: str) -> Outcome:
        """Turn one device on/off/toggle: router → home → lights → tv."""
        name = one_line(device, 120) or "device"
        routed = self.route(f"turn {action} the {name}")
        if routed is not None:
            return self._outcome_from_answer(routed)
        if self.available("home"):
            result = self.run(["home", action, name, "--json"])
            if result.ok:
                return Outcome(True, f"Okay, {_past_tense(action)} the {name}.",
                               detail=f"navig home {action} {name}")
            if not result.missing:
                return self._failure("navig home", _device_phrase(action, name), result)
        if self.available("lights") and action in ("on", "off"):
            result = self.run(["lights", action, name, "--json"])
            if result.ok:
                return Outcome(True, f"Okay, {_past_tense(action)} the {name}.",
                               detail=f"navig lights {action} {name}")
            if not result.missing:
                return self._failure("navig lights", _device_phrase(action, name), result)
        if action in ("on", "off") and self.available("tv"):
            outcome = self._tv_power(action)
            if outcome is not None:
                return outcome
        if action == "toggle" and self.available("lights"):
            return Outcome(
                False,
                f"I can't toggle the {name} through the lights command. Say turn on or turn off.",
                detail="navig lights has no toggle",
            )
        return Outcome(
            False,
            "I can't control devices yet: the home control plugin isn't installed. "
            "Install navig-home, then add your devices with navig home add.",
            detail="no device backend",
        )

    def set_value(self, device: str, assignment: str) -> Outcome:
        """Set ``brightness=<n>`` or ``temp=<kelvin>`` on one device."""
        name = one_line(device, 120) or "device"
        key, _, raw = assignment.partition("=")
        if key == "brightness":
            utterance = f"set the {name} brightness to {raw} percent"
        elif key == "temp":
            utterance = f"set the {name} colour temperature to {raw} kelvin"
        else:
            utterance = f"set the {name} to {raw}"
        routed = self.route(utterance)
        if routed is not None:
            return self._outcome_from_answer(routed)
        if self.available("home"):
            result = self.run(["home", "set", name, assignment, "--json"])
            if result.ok:
                return Outcome(True, f"Okay, set the {name} to {_value_spoken(assignment)}.",
                               detail=f"navig home set {name} {assignment}")
            if not result.missing:
                return self._failure("navig home", f"set the {name}", result)
        if self.available("lights"):
            key, _, raw = assignment.partition("=")
            if key == "brightness":
                result = self.run(["lights", "brightness", raw, name, "--json"])
                if result.ok:
                    return Outcome(True, f"Okay, set the {name} to {raw} percent.",
                                   detail=f"navig lights brightness {raw} {name}")
                if not result.missing:
                    return self._failure("navig lights", f"set the {name}", result)
            elif key == "temp":
                result = self.run(["lights", "temp", raw, name, "--json"])
                if result.ok:
                    return Outcome(True, f"Okay, set the {name} to {raw} kelvin.",
                                   detail=f"navig lights temp {raw} {name}")
                if not result.missing:
                    return self._failure("navig lights", f"set the {name}", result)
        return Outcome(
            False,
            "I can't set that value yet: the home control plugin isn't installed. "
            "Install navig-home, then try again.",
            detail="no set-value backend",
        )

    def _tv_power(self, action: str) -> Outcome | None:
        status = self.run(["tv", "status", "--json"])
        payload = json_payload(status)
        awake: bool | None = None
        if isinstance(payload, dict) and isinstance(payload.get("tv"), dict):
            value = payload["tv"].get("awake")
            awake = bool(value) if isinstance(value, bool) else None
        if action == "on":
            if awake is True:
                return Outcome(True, "The TV is already on.", detail="navig tv status")
            result = self.run(["tv", "power", "--on", "--json"])
            if result.ok:
                return Outcome(True, "Okay, turned on the TV.", detail="navig tv power --on")
            return self._failure("navig tv", "turn on the TV", result)
        if awake is False:
            return Outcome(True, "The TV is already off.", detail="navig tv status")
        result = self.run(["tv", "power", "--json"])
        if result.ok:
            return Outcome(True, "Okay, turned off the TV.", detail="navig tv power")
        return self._failure("navig tv", "turn off the TV", result)

    # ── vacuum ──────────────────────────────────────────────────────────────

    def vacuum(self, action: str, device: str = "") -> Outcome:
        routed = self.route(
            f"{action} the vacuum" + (f" {one_line(device, 120)}" if one_line(device) else "")
        )
        if routed is not None:
            return self._outcome_from_answer(routed)
        if not self.available("home"):
            return Outcome(
                False,
                "The home control plugin isn't installed, so I can't drive the vacuum. "
                "Install navig-home, then add the vacuum with navig home add.",
                detail="navig home missing",
            )
        target = one_line(device, 120)
        if not target:
            target = self._find_vacuum()
        if not target:
            return Outcome(
                False,
                "I couldn't find a vacuum in your home inventory. Add one with navig home add.",
                detail="no vacuum in inventory",
            )
        result = self.run(["home", "vacuum", target, action, "--json"])
        if result.ok:
            return Outcome(
                True,
                f"Okay, the vacuum will {_vacuum_spoken(action)}.",
                detail=f"navig home vacuum {target} {action}",
            )
        return self._failure("navig home", f"{action} the vacuum", result)

    def _find_vacuum(self) -> str:
        for entry in self.inventory():
            if str(entry.get("kind", "")).strip().lower() == "vacuum":
                return one_line(entry.get("id") or entry.get("name") or "", 120)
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
            return self._outcome_from_answer(routed)
        if self.available("home"):
            result = self.run(["home", "status", "--json"])
            if result.ok:
                line = _summarize_home_status(json_payload(result))
                if line:
                    return Outcome(True, line, detail="navig home status", title="NAVIG home status")
            elif not result.missing:
                return self._failure("navig home", "read the home status", result)
        if self.available("lights"):
            result = self.run(["lights", "status", "--json"])
            if result.ok:
                summary = _summary_for_providers(json_payload(result))
                if summary:
                    return Outcome(True, f"Lights. {summary}", detail="navig lights status")
            elif not result.missing:
                return self._failure("navig lights", "read the lights status", result)
        if self.available("tv"):
            result = self.run(["tv", "status", "--json"])
            if result.ok:
                summary = _summarize_tv_status(json_payload(result))
                if summary:
                    return Outcome(True, summary, detail="navig tv status")
        return Outcome(
            False,
            "I couldn't read any home status yet. Install navig-home, or configure "
            "navig lights, then try again.",
            detail="no status backend",
        )

    def brief(self) -> Outcome:
        if not self.available("brief"):
            return Outcome(
                False,
                "NAVIG brief isn't installed on this machine, so I can't read it. "
                "Add the brief command, then ask again.",
                detail="navig brief missing",
            )
        result = self.run(["brief"])
        text = one_line(result.stdout, 500)
        if result.ok and text:
            return Outcome(True, text, detail="navig brief", title="NAVIG brief")
        return self._failure("navig brief", "read the brief", result)

    def ask(self, action: str) -> Outcome:
        """Run one of the fixed, read-only AskNavig actions."""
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
        return Outcome(
            False,
            "I can check status, list devices, scan the network, or check providers. "
            "I can't run arbitrary commands by voice.",
            detail="ask action not whitelisted",
        )

    def _ask_lights(self) -> Outcome:
        if not self.available("lights"):
            return Outcome(False, "The lights command isn't installed.", detail="navig lights missing")
        result = self.run(["lights", "status", "--json"])
        if result.ok:
            summary = _summary_for_providers(json_payload(result))
            if summary:
                return Outcome(True, f"Lights. {summary}", detail="navig lights status")
        return self._failure("navig lights", "read the lights status", result)

    def _ask_tv(self) -> Outcome:
        if not self.available("tv"):
            return Outcome(False, "The TV command isn't installed.", detail="navig tv missing")
        result = self.run(["tv", "status", "--json"])
        if result.ok:
            summary = _summarize_tv_status(json_payload(result))
            if summary:
                return Outcome(True, summary, detail="navig tv status")
        return self._failure("navig tv", "read the TV status", result)

    def _ask_devices(self) -> Outcome:
        if not self.available("home"):
            return Outcome(
                False,
                "The home control plugin isn't installed. Install navig-home to keep an inventory.",
                detail="navig home missing",
            )
        entries = self.inventory()
        if not entries:
            return Outcome(
                False,
                "Your home inventory is empty. Add a device with navig home add.",
                detail="empty inventory",
            )
        names = [one_line(entry.get("name") or entry.get("id") or "", 60) for entry in entries]
        names = [name for name in names if name]
        shown = names[:8]
        text = f"You have {len(names)} device{'s' if len(names) != 1 else ''}: " + ", ".join(shown)
        if len(names) > len(shown):
            text += f", and {len(names) - len(shown)} more"
        return Outcome(True, text + ".", detail="navig home list", title="NAVIG devices")

    def _ask_scan(self) -> Outcome:
        if not self.available("home"):
            return Outcome(
                False, "The home control plugin isn't installed.", detail="navig home missing"
            )
        result = self.run(["home", "scan", "--json"])
        if result.ok:
            return Outcome(
                True,
                _summarize_scan(json_payload(result)),
                detail="navig home scan",
                title="NAVIG network scan",
            )
        return self._failure("navig home", "scan the network", result)

    def _ask_providers(self) -> Outcome:
        if not self.available("home"):
            return Outcome(
                False, "The home control plugin isn't installed.", detail="navig home missing"
            )
        result = self.run(["home", "providers", "--json"])
        if result.ok:
            payload = json_payload(result)
            summary = _summarize_home_providers(payload)
            if not summary and isinstance(payload, dict):
                summary = _summary_for_providers(payload) or one_line(json.dumps(payload), 300)
            if summary:
                return Outcome(True, summary, detail="navig home providers")
        return self._failure("navig home", "check providers", result)

    # ── speech ──────────────────────────────────────────────────────────────

    def speak(self, text: str, room: str = "") -> Outcome:
        """Speak through navig-home, or Home Assistant notify, or say honestly that nothing spoke."""
        message = one_line(text, 500)
        if not message:
            return Outcome(False, "There's nothing to say.", detail="empty text")
        place = one_line(room, MAX_ROOM_CHARS)
        home_error = ""
        if self.available("home"):
            argv = ["home", "speak", message]
            if place:
                argv += ["--room", place]
            result = self.run([*argv, "--json"], timeout=30.0)
            if result.ok:
                delivered = _delivered_channels(json_payload(result))
                if delivered:
                    return Outcome(
                        True,
                        f"Spoke{(' in the ' + place) if place else ''}.",
                        detail=f"via navig home speak ({len(delivered)} channel(s))",
                    )
                home_error = "navig home speak reported no delivered channel"
            else:
                home_error = failure_detail(result, "navig home speak")
        else:
            home_error = "navig home is not installed"
        if self.settings.ha_url and self.settings.ha_token:
            try:
                service = self._ha_notify(message, place)
            except (RuntimeError, ValueError) as exc:
                return Outcome(
                    False,
                    "I couldn't speak that through Home Assistant either.",
                    detail=one_line(f"{home_error}; {exc}", 300),
                )
            return Outcome(True, "Spoke through Home Assistant.", detail=f"HA {service}")
        return Outcome(
            False,
            "I didn't speak that: no speaker backend is available. Install navig-home, "
            "or set homeassistant.url and homeassistant.token so I can use Home Assistant notify.",
            detail=home_error,
        )

    def _ha_notify(self, message: str, room: str) -> str:
        service = (self.settings.ha_notify_service or "notify.notify").strip()
        if service.count(".") != 1 or not all(
            part.isidentifier() for part in service.split(".")
        ):
            raise ValueError("alexa.ha_notify_service must look like domain.service")
        url = f"{self.settings.ha_url}/api/services/{service.replace('.', '/')}"
        body: dict[str, Any] = {"message": message}
        if room:
            body["target"] = [room]
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {self.settings.ha_token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - configured HTTPS/HTTP target
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Home Assistant returned HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise RuntimeError(
                f"Home Assistant is unreachable ({type(exc).__name__})"
            ) from None
        if not 200 <= int(status) < 300:
            raise RuntimeError(f"Home Assistant returned HTTP {status}")
        return service


def _past_tense(action: str) -> str:
    return {"on": "turned on", "off": "turned off", "toggle": "toggled"}.get(action, action)


def _device_phrase(action: str, name: str) -> str:
    return f"{_past_tense(action).replace('turned ', 'turn ')} the {name}"


def _vacuum_spoken(action: str) -> str:
    return {
        "start": "start cleaning",
        "pause": "pause",
        "stop": "stop",
        "dock": "go back to its dock",
        "spot": "spot clean",
        "locate": "make a sound so you can find it",
    }.get(action, action)


def _value_spoken(assignment: str) -> str:
    key, _, raw = assignment.partition("=")
    if key == "brightness":
        return f"{raw} percent"
    if key == "temp":
        return f"{raw} kelvin"
    return assignment


def _summarize_home_status(payload: Any) -> str:
    """A one-line status from the shapes navig-home emits, without hard-coding its internals."""
    if not isinstance(payload, dict):
        return ""
    parts: list[str] = []
    devices = payload.get("devices")
    entries: list[dict[str, Any]] = []
    if isinstance(devices, list):
        entries = [entry for entry in devices if isinstance(entry, dict)]
        parts.append(f"{len(entries)} device{'s' if len(entries) != 1 else ''}")
        reachable = sum(1 for entry in entries if _entry_reachable(entry))
        if reachable:
            parts.append(f"{reachable} responding")
    for kind in ("vacuum", "climate", "humidifier"):
        entry = next(
            (item for item in entries if str(item.get("kind", "")).lower() == kind), None
        )
        if not isinstance(entry, dict):
            continue
        state = entry.get("state") if isinstance(entry.get("state"), dict) else {}
        label = state.get("status") or state.get("state") or state.get("mode") or entry.get("power")
        if isinstance(label, str) and label.strip() and label != "unknown":
            parts.append(f"{kind} {label.strip()}")
    providers = payload.get("providers")
    if isinstance(providers, list) and providers:
        states = [entry for entry in providers if isinstance(entry, dict)]
        ready = [entry for entry in states if entry.get("ready")]
        if len(ready) < len(states):
            parts.append(f"{len(ready)} of {len(states)} providers ready")
    if not parts:
        if isinstance(payload.get("ok"), bool):
            return "The home status command answered, but reported no devices." if payload["ok"] else ""
        return ""
    return "Home: " + ", ".join(parts) + "."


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
        if isinstance(online, bool):
            return online
        return bool(state)
    text = str(state or "").strip().lower()
    return bool(text) and text not in {"offline", "unreachable", "unavailable", "unknown"}


def _summarize_scan(payload: Any) -> str:
    if not isinstance(payload, dict):
        return "The network scan finished."
    hosts = payload.get("hosts")
    total = len(hosts) if isinstance(hosts, list) else 0
    candidates = payload.get("iot_candidates")
    if not isinstance(candidates, int):
        candidates = sum(
            1
            for host in hosts or []
            if isinstance(host, dict) and str(host.get("kind", "other")).lower() != "other"
        )
    text = f"The scan found {total} host{'s' if total != 1 else ''}"
    if candidates:
        text += f" and {candidates} smart-home candidate{'s' if candidates != 1 else ''}"
    return text + "."


def _summarize_home_providers(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    states = payload.get("providers")
    if not isinstance(states, list) or not states:
        return ""
    ready = [
        str(entry.get("provider"))
        for entry in states
        if isinstance(entry, dict) and entry.get("ready")
    ]
    needing = [
        str(entry.get("provider"))
        for entry in states
        if isinstance(entry, dict) and not entry.get("ready")
    ]
    text = f"{len(ready)} of {len(states)} providers ready"
    if ready:
        text += ": " + ", ".join(sorted(ready))
    if needing:
        text += ". Needs setup: " + ", ".join(sorted(needing))
    return text + "."


def _delivered_channels(payload: Any) -> list[Any]:
    if isinstance(payload, dict):
        delivered = payload.get("delivered")
        if isinstance(delivered, list):
            return delivered
    return []


def _summarize_tv_status(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    tv = payload.get("tv")
    if isinstance(tv, dict) and tv:
        awake = tv.get("awake")
        name = one_line(tv.get("model") or "TV", 40)
        if awake is True:
            app = one_line(tv.get("current_app") or "", 60)
            return f"The {name} is on" + (f", showing {app}." if app else ".")
        if awake is False:
            return f"The {name} is off."
    return ""
