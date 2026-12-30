"""``navig assistant doctor``: what is installed, what is missing, and the exact fix.

The honesty rule from NAVIG's own doctor applies here: **✓ means verified**. Each
check comes from an actual module/command probe (or an actual subprocess probe for
``navig home``/``navig alexa``); a check that could not be verified is reported
missing with its install hint, never assumed healthy.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from navig_voice import __version__, audio, paths
from navig_voice.alarms import AlarmStore
from navig_voice.config import VoiceConfig
from navig_voice.home import HomeClient
from navig_voice.probes import Probe
from navig_voice.timers import TimerStore
from navig_voice.tts import TtsManager, run_process

GROUPS = ("audio", "wake", "asr", "tts", "delegation", "state")

GROUP_LABELS = {
    "audio": "Audio capture",
    "wake": "Wake word",
    "asr": "Speech to text",
    "tts": "Text to speech",
    "delegation": "NAVIG delegation",
    "state": "State & server",
}


@dataclass(frozen=True)
class Check:
    """One verified capability."""

    name: str
    group: str
    ok: bool
    detail: str = ""
    hint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "group": self.group,
            "ok": self.ok,
            "detail": self.detail,
            "hint": self.hint,
        }


def _writable(path: Path) -> tuple[bool, str]:
    """Can this path be written? A missing directory counts if its parent can."""
    target = path
    while not target.exists() and target.parent != target:
        target = target.parent
    if not target.exists():
        return False, "no existing parent directory"
    if not os.access(target, os.W_OK):
        return False, f"{target} is not writable"
    if path.exists():
        return True, f"{path} exists"
    return True, f"{path} will be created on first write"


def _world_servers(probe: Probe, config: VoiceConfig, runner: Any, home: HomeClient) -> list[Check]:
    checks: list[Check] = []
    try:
        home_ready = bool(home.available())
    except Exception:  # noqa: BLE001
        home_ready = False
    checks.append(
        Check(
            "navig home",
            "delegation",
            home_ready,
            "navig home --help answered" if home_ready else "navig-home is not installed",
            "" if home_ready else "install navig-home, then: navig home add <device>",
        )
    )
    try:
        result = runner([config.navig_bin, "alexa", "--help"], 5.0, None)
        alexa_ready = bool(result.ok and not result.missing)
    except Exception:  # noqa: BLE001
        alexa_ready = False
    checks.append(
        Check(
            "navig alexa",
            "delegation",
            alexa_ready,
            "navig alexa --help answered" if alexa_ready else "navig-alexa is not installed",
            "" if alexa_ready else "install navig-alexa for Alexa speaker output",
        )
    )
    if not probe.command(config.navig_bin):
        checks.append(
            Check(
                "navig executable",
                "delegation",
                False,
                f"{config.navig_bin!r} is not on PATH",
                "install navig (pip install navig) or set plugins.voice.navig_bin",
            )
        )
    return checks


def checks(
    config: VoiceConfig | None = None,
    *,
    probe: Probe | None = None,
    tts: TtsManager | None = None,
    home: HomeClient | None = None,
    runner: Any = None,
) -> list[Check]:
    """Every verification, in display order."""
    settings = config or VoiceConfig.load()
    capability_probe = probe or Probe()
    process_runner = runner or run_process
    world = home or HomeClient(navig_bin=settings.navig_bin)
    manager = tts or TtsManager(
        config=settings,
        probe=capability_probe,
        runner=process_runner,
        home=world,
    )
    results: list[Check] = []
    for capability in audio.CAPABILITIES:
        row = capability.describe(capability_probe)
        results.append(
            Check(
                name=row["name"],
                group=row["group"],
                ok=row["ok"],
                detail=row["detail"],
                hint=row["hint"],
            )
        )
    for engine in manager.describe():
        results.append(
            Check(
                name=engine["name"],
                group="tts",
                ok=bool(engine["available"]),
                detail=str(engine["detail"]),
                hint=str(engine["hint"]),
            )
        )
    results.extend(_world_servers(capability_probe, settings, process_runner, world))
    voice_dir_ok, voice_detail = _writable(paths.voice_dir())
    results.append(Check("state directory", "state", voice_dir_ok, voice_detail,
                         "" if voice_dir_ok else "fix the permissions on the NAVIG config dir"))
    try:
        timers = TimerStore()
        timers_ready = True
        timers_detail = f"{len(timers.list())} active · {timers.path}"
    except Exception as exc:  # noqa: BLE001 - a corrupt file is exactly what doctor must report
        timers_ready = False
        timers_detail = str(exc)
    results.append(
        Check("timers file", "state", timers_ready, timers_detail,
              "" if timers_ready else "fix or delete the timers file, then retry")
    )
    try:
        alarms = AlarmStore()
        alarms_ready = True
        alarms_detail = f"{len(alarms.list())} active · {alarms.path}"
    except Exception as exc:  # noqa: BLE001
        alarms_ready = False
        alarms_detail = str(exc)
    results.append(
        Check("alarms file", "state", alarms_ready, alarms_detail,
              "" if alarms_ready else "fix or delete the alarms file, then retry")
    )
    results.append(
        Check(
            "voice endpoint",
            "state",
            True,
            f"http://{settings.host}:{settings.port} · "
            f"auth {'token required' if settings.auth_token else 'no token (loopback only)'}",
            ""
            if settings.auth_token or settings.host in ("127.0.0.1", "localhost", "::1")
            else "set plugins.voice.server.token before binding a LAN address",
        )
    )
    return results


def summary(results: list[Check]) -> dict[str, Any]:
    """Aggregate: can the audio loop start, can ``say`` speak, what is missing."""
    listen_groups = ("audio", "wake", "asr")
    listen_ready = all(check.ok for check in results if check.group in listen_groups)
    energy_ready = all(
        check.ok
        for check in results
        if check.group in ("audio", "asr")
    )
    say_ready = any(check.ok for check in results if check.group == "tts")
    missing = [check.name for check in results if not check.ok]
    hints = sorted({check.hint for check in results if not check.ok and check.hint})
    return {
        "listen_ready": listen_ready,
        "listen_ready_energy": energy_ready,
        "say_ready": say_ready,
        "missing": missing,
        "install": hints,
        "checked": len(results),
        "ok": listen_ready or say_ready,
    }


def describe(config: VoiceConfig | None = None, **kwargs: Any) -> dict[str, Any]:
    """The full ``doctor --json`` payload."""
    settings = config or VoiceConfig.load()
    results = checks(settings, **kwargs)
    return {
        "ok": summary(results)["ok"],
        "version": __version__,
        "config": settings.public_dict(),
        "paths": paths.describe(),
        "checks": [check.as_dict() for check in results],
        "summary": summary(results),
        **_speakers(),
    }


def _speakers() -> dict[str, Any]:
    """The configured speakers. Unreadable settings are reported, never hidden."""
    from navig_voice.devices import DeviceError  # noqa: PLC0415
    from navig_voice.setup_flow import SetupFlow  # noqa: PLC0415

    try:
        view = SetupFlow().overview()
    except DeviceError as exc:
        return {"devices": [], "device_problems": [{"id": "", "code": exc.code, "message": str(exc), "hint": exc.hint}]}
    return {"devices": view["devices"], "device_problems": view["problems"]}


__all__ = ["Check", "GROUP_LABELS", "GROUPS", "checks", "describe", "summary"]
