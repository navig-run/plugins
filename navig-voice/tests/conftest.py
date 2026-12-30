"""Shared test helpers: no network, no audio device, no subprocess.

``FakeHome`` stands in for ``navig-home`` (the CLI seam), ``FakeProbe`` for the
capability probes, and every store is pointed at a temporary ``NAVIG_CONFIG_DIR``
so tests can never touch the operator's timers, alarms, plan table or profile.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from navig_voice.alarms import AlarmStore
from navig_voice.config import VoiceConfig
from navig_voice.engine import VoiceEngine
from navig_voice.home import CommandResult
from navig_voice.persona import load_persona
from navig_voice.plans import PlanStore
from navig_voice.profile import ProfileStore
from navig_voice.resolve import Resolver
from navig_voice.session import SessionState
from navig_voice.timers import TimerStore

DEVICES: tuple[dict[str, Any], ...] = (
    {
        "id": "desk-lamp",
        "name": "Desk lamp",
        "room": "Office",
        "kind": "light",
        "provider": "govee",
        "capabilities": ["power", "brightness", "color", "color_temp"],
    },
    {
        "id": "office-light",
        "name": "Office light",
        "room": "Office",
        "kind": "light",
        "provider": "ha",
        "capabilities": ["power", "brightness"],
    },
    {
        "id": "aspirateur",
        "name": "Aspirateur",
        "room": "",
        "kind": "vacuum",
        "provider": "ha",
        "capabilities": ["vacuum"],
    },
    {
        "id": "clim",
        "name": "Clim",
        "room": "Salon",
        "kind": "climate",
        "provider": "ha",
        "capabilities": ["power", "target_temp", "mode", "fan"],
    },
)


class FakeProbe:
    """A capability probe answering from explicit sets."""

    def __init__(
        self,
        *,
        modules: tuple[str, ...] = (),
        commands: tuple[str, ...] = (),
        platform: str = "win32",
        env: tuple[str, ...] = (),
    ) -> None:
        self.modules = set(modules)
        self.commands = set(commands)
        self._platform = platform
        self._env = set(env)

    def module(self, name: str) -> bool:
        return name in self.modules

    def command(self, name: str) -> bool:
        return name in self.commands

    def path_of(self, name: str) -> str:
        return f"C:/fake/{name}.exe" if name in self.commands else name

    def platform(self) -> str:
        return self._platform

    def env(self, name: str) -> bool:
        return name in self._env


class FrozenClock:
    """A timezone-aware clock the tests can advance without sleeping."""

    def __init__(self, moment: datetime | None = None) -> None:
        self.moment = moment or datetime(2026, 10, 21, 18, 30, tzinfo=timezone.utc).astimezone()

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment = self.moment + timedelta(seconds=seconds)


class FakeHome:
    """Stands in for the ``navig home`` CLI; records calls, never spawns anything."""

    def __init__(
        self,
        *,
        available: bool = True,
        devices: list[dict[str, Any]] | None = None,
        failing: tuple[str, ...] = (),
        failing_devices: tuple[str, ...] = (),
        speak_delivered: tuple[str, ...] = ("ha",),
        status_payload: dict[str, Any] | None = None,
    ) -> None:
        self._available = available
        self.devices = list(DEVICES if devices is None else devices)
        self.failing = set(failing)
        self.failing_devices = set(failing_devices)
        self.speak_delivered = list(speak_delivered)
        self.status_payload = status_payload
        self.calls: list[tuple[str, Any]] = []

    def available(self) -> bool:
        self.calls.append(("available", None))
        return self._available

    def inventory(self) -> list[dict[str, Any]]:
        self.calls.append(("inventory", None))
        return list(self.devices) if self._available else []

    def find_vacuum(self) -> str:
        for device in self.devices:
            if device.get("kind") == "vacuum":
                return str(device.get("id") or "")
        return ""

    def _result(self, method: str, payload: dict[str, Any], device: str = "") -> CommandResult:
        self.calls.append((method, payload))
        if method in self.failing or device in self.failing_devices:
            return CommandResult(
                ok=False,
                stderr=json.dumps({"ok": False, "error": f"{method} failed for {device}"}),
                returncode=1,
            )
        body = {"ok": True, "provider": "ha", "device": device, **payload}
        return CommandResult(ok=True, stdout=json.dumps(body))

    def power(self, action: str, device: str) -> CommandResult:
        return self._result("power", {"action": action}, device)

    def set_value(self, device: str, assignment: str) -> CommandResult:
        return self._result("set", {"assignment": assignment}, device)

    def vacuum(self, action: str, device: str) -> CommandResult:
        return self._result("vacuum", {"action": action}, device)

    def climate(self, device: str, action: str, value: str) -> CommandResult:
        return self._result("climate", {"action": action, "value": value}, device)

    def scene(self, name: str) -> CommandResult:
        return self._result("scene", {"scene": name})

    def status(self) -> CommandResult:
        if self.status_payload is not None:
            return CommandResult(ok=True, stdout=json.dumps(self.status_payload))
        rows = []
        for device in self.devices:
            rows.append(
                {
                    "device": device["id"],
                    "name": device["name"],
                    "room": device.get("room", ""),
                    "kind": device["kind"],
                    "provider": device.get("provider", "ha"),
                    "ok": True,
                    "ready": True,
                    "power": "on",
                    "state": {"power": "on", "attributes": {}},
                }
            )
        return CommandResult(
            ok=True,
            stdout=json.dumps(
                {
                    "ok": True,
                    "count": len(rows),
                    "devices": rows,
                    "providers": [{"provider": "ha", "ready": True}],
                }
            ),
        )

    def list_devices(self) -> CommandResult:
        return CommandResult(
            ok=True, stdout=json.dumps({"ok": True, "devices": self.devices})
        )

    def speak(self, text: str, room: str = "") -> CommandResult:
        self.calls.append(("speak", {"text": text, "room": room}))
        return CommandResult(
            ok=True,
            stdout=json.dumps(
                {
                    "ok": True,
                    "text": text,
                    "delivered": [{"channel": name} for name in self.speak_delivered],
                    "skipped": [],
                }
            ),
        )

    def payload(self, result: CommandResult) -> Any:
        try:
            return json.loads(result.stdout) if result.stdout else None
        except ValueError:
            return None


@pytest.fixture
def state_dir(tmp_path, monkeypatch) -> Any:
    """Point NAVIG_CONFIG_DIR at a temp dir so no real state is read or written."""
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def config() -> VoiceConfig:
    return VoiceConfig()


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


@pytest.fixture
def fake_probe() -> type[FakeProbe]:
    return FakeProbe


@pytest.fixture
def fake_home() -> type[FakeHome]:
    return FakeHome


@pytest.fixture
def make_engine(state_dir, config, clock):
    """Build a VoiceEngine wired to temp state and a FakeHome."""

    def build(
        *,
        home: Any = None,
        language: str = "auto",
        persona_name: str = "NAVIG",
        plan_ttl: float = 300.0,
        plan_clock: Any = None,
        router: Any = None,
    ) -> VoiceEngine:
        home_client = home if home is not None else FakeHome()
        settings = config.with_overrides(language=language)
        return VoiceEngine(
            config=settings,
            home=home_client,
            resolver=Resolver(home_client),
            timers=TimerStore(clock=clock),
            alarms=AlarmStore(clock=clock),
            profile=ProfileStore(),
            persona=load_persona(persona_name),
            plan_store=PlanStore(clock=plan_clock),
            session=SessionState(),
            router=router,
        )

    return build
