"""The voice persona: the name and the lines, with optional operator overrides.

Defaults come from :mod:`navig_voice.i18n`. ``~/.navig/voice/persona.yaml`` may
override the name and any line, per language::

    name: NAVIG

    en:
      identity: "I'm NAVIG, running locally."
      greeting: "Morning."

    fr:
      greeting: "Salut."

A missing or unreadable persona file is not fatal — the defaults are used and the
problem is recorded on :attr:`Persona.problem` (the file is never written here).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from navig_voice import i18n, paths


@dataclass
class Persona:
    """The voice's identity, resolved for the current language."""

    name: str = "NAVIG"
    lines: dict[str, dict[str, str]] = field(default_factory=dict)
    problem: str = ""

    def line(self, key: str, language: str) -> str:
        lang = i18n.normalise_language(language)
        return str(self.lines.get(lang, {}).get(key, "")).strip()

    def identity(self, language: str) -> str:
        return self.line("identity", language) or i18n.t("identity", language, name=self.name)

    def greeting(self, language: str, hour: int, name: str = "") -> str:
        """A time-of-day greeting, personalised when the profile has a name."""
        lang = i18n.normalise_language(language)
        override = self.line("greeting", lang)
        if override:
            return override
        greeting = i18n.t(i18n.greeting_key(hour), lang)
        if name:
            greeting = greeting.rstrip(".") + f", {name}."
        return greeting

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "lines": self.lines, "problem": self.problem}


def load_persona(config_name: str = "NAVIG", path: Path | None = None) -> Persona:
    """Read the persona file; fall back to defaults, never crash on bad YAML."""
    persona = Persona(name=(config_name or "NAVIG").strip() or "NAVIG")
    target = path or paths.persona_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return persona
    except OSError as exc:
        persona.problem = f"could not read {target}: {exc}"
        return persona
    try:
        import yaml  # noqa: PLC0415 - optional; only a persona override needs it
    except ImportError:
        persona.problem = "PyYAML is not installed, so persona.yaml is ignored"
        return persona
    try:
        data = yaml.safe_load(raw) or {}
    except Exception as exc:  # noqa: BLE001 - a decoration file must not break the voice
        persona.problem = f"{target} is not valid YAML: {exc}"
        return persona
    if not isinstance(data, dict):
        persona.problem = f"{target} must contain a mapping"
        return persona
    name = str(data.get("name") or "").strip()
    if name:
        persona.name = name
    for language in i18n.LANGUAGES:
        section = data.get(language)
        if isinstance(section, dict):
            persona.lines[language] = {
                str(key): str(value)
                for key, value in section.items()
                if isinstance(value, (str, int, float)) and str(value).strip()
            }
    return persona
