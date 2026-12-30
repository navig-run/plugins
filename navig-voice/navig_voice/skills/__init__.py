"""The built-in skill registry: one import point, one declaration order.

Add a skill by writing ``navig_voice/skills/<thing>.py`` with a
:class:`~navig_voice.skills.base.VoiceSkill` subclass (a ``manifest`` plus
``handle`` and, for state changes, ``propose``/``commit``) and appending an
instance here. The manifest is the tool schema: ``GET /skills`` and the
unknown-intent examples both read it.
"""

from __future__ import annotations

from navig_voice.skills.alarms import AlarmSkill
from navig_voice.skills.base import (
    Reply,
    SkillContext,
    SkillManifest,
    SkillRegistry,
    SlotSpec,
    VoiceSkill,
)
from navig_voice.skills.chat import ChatSkill
from navig_voice.skills.help import HelpSkill
from navig_voice.skills.home import HomeSkill
from navig_voice.skills.media import MediaSkill
from navig_voice.skills.notes import NotesSkill
from navig_voice.skills.pc import PcSkill
from navig_voice.skills.persona import PersonaSkill
from navig_voice.skills.session_skill import SessionSkill
from navig_voice.skills.status import StatusSkill
from navig_voice.skills.time_skill import TimeSkill
from navig_voice.skills.timers import TimerSkill

__all__ = [
    "AlarmSkill",
    "ChatSkill",
    "HelpSkill",
    "HomeSkill",
    "MediaSkill",
    "NotesSkill",
    "PcSkill",
    "PersonaSkill",
    "Reply",
    "SessionSkill",
    "SkillContext",
    "SkillManifest",
    "SkillRegistry",
    "SlotSpec",
    "StatusSkill",
    "TimeSkill",
    "TimerSkill",
    "VoiceSkill",
    "builtin_registry",
]


def builtin_registry() -> SkillRegistry:
    """Every built-in skill, in declaration order."""
    registry = SkillRegistry()
    for skill in (
        HomeSkill(),
        TimerSkill(),
        AlarmSkill(),
        StatusSkill(),
        TimeSkill(),
        HelpSkill(),
        PersonaSkill(),
        NotesSkill(),
        PcSkill(),
        MediaSkill(),
        SessionSkill(),
        ChatSkill(),
    ):
        registry.register(skill)
    return registry
