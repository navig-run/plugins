"""Packaging and the skill-manifest contract: entry points, coverage, lazy imports."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from navig_voice import __version__, nlu
from navig_voice.commands.voice import CMD, app
from navig_voice.skills import builtin_registry
from navig_voice.skills.base import Reply, SkillManifest, SkillRegistry, VoiceSkill

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _pyproject() -> dict:
    return tomllib.loads((PLUGIN_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_package_metadata():
    project = _pyproject()["project"]
    assert project["name"] == "navig-voice"
    assert project["requires-python"] == ">=3.10"
    assert __version__ == project["version"]


def test_entry_points_are_declared():
    project = _pyproject()["project"]
    assert project["scripts"]["navig-voice"] == "navig_voice.cli:main"
    assert project["entry-points"]["navig.commands"]["assistant"] == (
        "navig_voice.commands.voice:app"
    )
    assert project["entry-points"]["navig.plugins"]["assistant"] == "navig_voice.plugin"


def test_entry_point_keys_do_not_collide_with_core_voice():
    """NAVIG core owns `navig voice`; the plugin must mount under its own verb."""
    entry_points = _pyproject()["project"]["entry-points"]
    assert "voice" not in entry_points["navig.commands"]
    assert "voice" not in entry_points["navig.plugins"]
    assert entry_points["navig.commands"]["assistant"]
    assert entry_points["navig.plugins"]["assistant"]


def test_optional_extras_are_declared():
    extras = _pyproject()["project"]["optional-dependencies"]
    assert "sounddevice" in " ".join(extras["audio"])
    assert "openwakeword" in " ".join(extras["wake"])
    assert "faster-whisper" in " ".join(extras["asr"])
    assert "piper-tts" in " ".join(extras["tts"])


def test_cli_registers_the_promised_verbs():
    names = {command.name for command in app.registered_commands}
    assert {"ask", "say", "serve", "listen", "doctor", "skills"} <= names
    groups = {group.name for group in app.registered_groups}
    assert {"timers", "alarms", "profile"} <= groups
    assert app.info.name == "assistant"
    assert CMD == "navig assistant"


def test_plugin_registers_the_assistant_module(monkeypatch):
    """The module id and surface are `assistant`, never core's `voice`."""
    import sys
    import types

    captured: dict = {}

    class ModuleDef:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class ModuleKind:
        APP = "app"

    registry = types.ModuleType("navig.modules.registry")
    registry.ModuleDef = ModuleDef
    registry.ModuleKind = ModuleKind
    registry.register_module = lambda module: captured.update(module=module)
    modules = types.ModuleType("navig.modules")
    monkeypatch.setitem(sys.modules, "navig.modules", modules)
    monkeypatch.setitem(sys.modules, "navig.modules.registry", registry)

    from navig_voice import plugin

    monkeypatch.setattr(plugin, "_REGISTERED", False)
    plugin.register()
    module = captured["module"]
    assert module.kwargs["id"] == "assistant"
    assert module.kwargs["surfaces"] == ["cli:assistant"]
    assert module.kwargs["label"]


def test_registry_covers_every_intent():
    registry = builtin_registry()
    skills = registry.all()
    assert len(skills) == 12
    assert len({skill.name for skill in skills}) == 12
    for intent in nlu.INTENTS:
        if intent == nlu.UNKNOWN_INTENT:
            assert registry.for_intent("unknown") is registry.get("help")
        else:
            assert registry.for_intent(intent) is not None, intent


def test_manifests_are_tool_schema_shaped():
    allowed_slot_types = {"device", "room", "duration", "time", "number", "enum", "action", "text"}
    for manifest in builtin_registry().manifests():
        assert manifest["name"]
        assert manifest["description"]
        assert manifest["acceptedIntents"]
        assert manifest["handler"].count(":") == 1
        for slot in manifest["slots"]:
            assert slot["type"] in allowed_slot_types
        assert all(isinstance(source, str) and source for source in manifest["dataSources"])


def test_registry_rejects_a_duplicate_skill():
    registry = SkillRegistry()
    skill = builtin_registry().get("help")
    registry.register(skill)
    try:
        registry.register(skill)
    except ValueError as exc:
        assert "already registered" in str(exc)
    else:  # pragma: no cover - duplicate registration must fail
        raise AssertionError("a duplicate skill was accepted")


class _HelpDuplicate(VoiceSkill):
    manifest = SkillManifest(
        name="help-duplicate",
        description="claims an intent another skill already has",
        accepted_intents=("help",),
    )

    def handle(self, parsed, ctx):
        return Reply(speech="duplicate", intent=parsed.intent, skill=self.name)


def test_registry_rejects_a_duplicate_intent():
    registry = SkillRegistry()
    registry.register(builtin_registry().get("help"))
    with pytest.raises(ValueError) as excinfo:
        registry.register(_HelpDuplicate())
    assert "claimed by" in str(excinfo.value)


def test_audio_and_tts_imports_are_lazy():
    """Importing the audio module must not import numpy/sounddevice/faster-whisper."""
    script = (
        "import sys; import navig_voice.audio, navig_voice.tts; "
        "optional = [name for name in ('numpy', 'sounddevice', 'faster_whisper', "
        "'openwakeword', 'pyttsx3', 'edge_tts') if name in sys.modules]; "
        "print(','.join(optional))"
    )
    env = {
        "PYTHONPATH": str(PLUGIN_ROOT),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    import os

    environment = {**os.environ, **env}
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=environment,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == ""


def test_cli_entry_point_is_callable():
    from navig_voice import cli

    assert callable(cli.main)
