"""Shared test helpers: a fake navig backend, a scripted runner, and settings.

Nothing here touches the network, spawns ``navig``, binds a port or writes a file: every
subprocess and HTTP seam is injected.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import pytest

from navig_alice.backend import CommandResult, Outcome
from navig_alice.config import Settings


class ScriptedRunner:
    """Stands in for ``run_navig``: returns scripted results and records every argv."""

    def __init__(
        self,
        responses: dict[tuple[str, ...], CommandResult] | None = None,
        default: CommandResult | None = None,
    ) -> None:
        self.responses = dict(responses or {})
        self.default = default or CommandResult(ok=True, stdout="{}")
        self.calls: list[list[str]] = []
        self.timeouts: list[float] = []

    def __call__(self, argv: list[str], timeout: float) -> CommandResult:
        self.calls.append(list(argv))
        self.timeouts.append(timeout)
        for key, result in self.responses.items():
            if tuple(argv[1:1 + len(key)]) == key:
                return result
        return self.default


def ok(stdout: str = "{}") -> CommandResult:
    return CommandResult(ok=True, stdout=stdout)


def fail(stderr: str = "boom", returncode: int = 2) -> CommandResult:
    return CommandResult(ok=False, stderr=stderr, returncode=returncode)


@dataclass
class FakeBackend:
    """Duck-typed :class:`navig_alice.backend.Backend` that records calls."""

    settings: Settings
    outcomes: dict[str, Outcome]
    inventory_entries: list[dict[str, Any]]
    available_verbs: dict[str, bool]
    calls: list[tuple[Any, ...]]

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        outcomes: dict[str, Outcome] | None = None,
        inventory: list[dict[str, Any]] | None = None,
        available: dict[str, bool] | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.outcomes = dict(outcomes or {})
        self.inventory_entries = list(inventory or [])
        self.available_verbs = dict(available or {})
        self.calls = []

    def _record(self, name: str, *args: Any) -> Outcome:
        self.calls.append((name, *args))
        scripted = self.outcomes.get(name)
        if scripted is not None:
            return scripted
        return Outcome(True, "device_on", {"action": "on", "device": "lamp"})

    def available(self, verb: str) -> bool:
        self.calls.append(("available", verb))
        return self.available_verbs.get(verb, False)

    def inventory(self) -> list[dict[str, Any]]:
        self.calls.append(("inventory",))
        return list(self.inventory_entries)

    def device(self, action: str, device: str) -> Outcome:
        self.calls.append(("device", action, device))
        return self.outcomes.get("device") or Outcome(
            True, f"device_{action}", {"action": action, "device": device}
        )

    def set_value(self, device: str, assignment: str) -> Outcome:
        self.calls.append(("set_value", device, assignment))
        return self.outcomes.get("set_value") or Outcome(
            True, "value_set", {"device": device, "kind": "brightness", "number": "40"}
        )

    def vacuum(self, action: str, device: str = "") -> Outcome:
        self.calls.append(("vacuum", action, device))
        return self.outcomes.get("vacuum") or Outcome(True, "vacuum", {"action": action})

    def status(self) -> Outcome:
        self.calls.append(("status",))
        return self.outcomes.get("status") or Outcome(
            True, "status_home", {"devices": 2, "responding": 1}
        )

    def brief(self) -> Outcome:
        self.calls.append(("brief",))
        return self.outcomes.get("brief") or Outcome(True, "brief", {"text": "all quiet"})

    def ask(self, action: str) -> Outcome:
        self.calls.append(("ask", action))
        scripted = self.outcomes.get(f"ask:{action}")
        if scripted is not None:
            return scripted
        if action == "devices":
            return Outcome(True, "devices", {"count": 2, "names": ["Lamp", "TV"], "more": 0})
        return Outcome(True, "status_home", {"devices": 2, "responding": 1})


class FakeStationClient:
    """Duck-typed :class:`navig_alice.station.StationClient` for the CLI tests."""

    def __init__(
        self,
        *,
        devices: list[dict[str, Any]] | None = None,
        rooms: dict[str, str] | None = None,
        result: Any = None,
        resolve_error: Exception | None = None,
        speaker_error: Exception | None = None,
    ) -> None:
        from navig_alice.station import ActionResult

        self._devices = list(devices or [])
        self._rooms = dict(rooms or {})
        self.result = result or ActionResult(True, status="DONE", request_id="req-1")
        self.resolve_error = resolve_error
        self.speaker_error = speaker_error
        self.calls: list[tuple[Any, ...]] = []

    def devices(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        self.calls.append(("devices", refresh))
        return list(self._devices)

    def rooms(self) -> dict[str, str]:
        return dict(self._rooms)

    def resolve(self, target: str) -> dict[str, Any]:
        self.calls.append(("resolve", target))
        if self.resolve_error is not None:
            raise self.resolve_error
        for device in self._devices:
            if target in (device.get("id"), device.get("name")):
                return device
        raise AssertionError(f"unexpected device {target!r}")

    def device(self, device_id: str) -> dict[str, Any]:
        self.calls.append(("device", device_id))
        for device in self._devices:
            if device.get("id") == device_id:
                return device
        raise AssertionError(f"unexpected id {device_id!r}")

    def find_speaker(self, target: str = "") -> dict[str, Any]:
        self.calls.append(("find_speaker", target))
        if self.speaker_error is not None:
            raise self.speaker_error
        return self._devices[0]

    def set_on_off(self, device_id: str, on: bool) -> Any:
        self.calls.append(("set_on_off", device_id, on))
        return self.result

    def speak(self, device_id: str, text: str) -> Any:
        self.calls.append(("speak", device_id, text))
        return self.result

    def command(self, device_id: str, text: str) -> Any:
        self.calls.append(("command", device_id, text))
        return self.result


@pytest.fixture
def settings() -> Settings:
    return Settings()


@pytest.fixture
def fake_backend() -> Callable[..., FakeBackend]:
    return FakeBackend


@pytest.fixture
def runner_factory() -> Callable[..., ScriptedRunner]:
    return ScriptedRunner


@pytest.fixture
def fake_station() -> Callable[..., FakeStationClient]:
    """The FakeStationClient class (instantiate per test with scripted devices)."""
    return FakeStationClient
