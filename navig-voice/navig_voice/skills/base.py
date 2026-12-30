"""The skill contract: a manifest (tool schema), a three-channel reply, and plan/commit.

A skill is NAVIG's version of an Alice scenario. Its :class:`SkillManifest` is the
tool manifest — name, mandatory description, accepted intents, the data sources
the orchestrator pre-fetches, the handler path and the typed slots. The same JSON
is what ``GET /skills`` publishes and what a future model-driven router would be
given, so the rules layer and the model see one declaration.

A state-changing action is expressed twice: :meth:`VoiceSkill.propose` is pure
(it resolves targets and returns a :class:`~navig_voice.plans.Proposal`), and
:meth:`VoiceSkill.commit` is the only effectful half. Read-only intents use
:meth:`VoiceSkill.handle`.

A :class:`Reply` carries the three channels the response model asks for:

* ``speech`` — what TTS says,
* ``display_text`` — what a screen/transcript shows (the OpenAI endpoint returns
  this as the message content),
* ``directives`` — client actions for a NAVIG surface (``open``/``highlight``),
  informational today, the seam for the Deck later.

:class:`Reply` is the **standalone copy** of core's ``navig.ui.answer.Answer``
(``core/navig/ui/answer.py`` + ``answer.schema.json``). A ``standalone`` plugin may
not import core, so this dataclass carries the same wire fields — including
``table`` (``{"columns": [...], "rows": [[...]]}``), ``json`` (the machine payload)
and the ``schema_version`` stamp — and ``tests/test_answer_parity.py`` validates
``as_dict()`` against the core JSON schema. Keep the two shapes in step: a field
added here must be added there, and vice versa.

Directives are normalised on the way out to the canonical wire shape
``{"type": "open"|"highlight"|"play", "params": {...}}``; the older flat
``{"type": ..., "target": ...}`` and ``{"kind": ...}`` forms remain accepted as
input (core tolerates them while producers migrate) and are folded into ``params``.
"""

from __future__ import annotations

from abc import ABC
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from navig_voice import i18n, plans
from navig_voice.nlu import Parsed
from navig_voice.resolve import SlotResolution

#: The one wire-contract version; ``core/navig/ui/answer.schema.json`` pins the same.
ANSWER_SCHEMA_VERSION = "1"

#: Fields only this standalone surface emits (consumers read ``skill``/``language``);
#: the core Answer contract declares neither, so the parity test excludes them.
STANDALONE_ONLY_KEYS = ("skill", "language", "needs_slot")


def wire_directive(directive: Mapping[str, Any]) -> dict[str, Any]:
    """Fold one directive into the canonical ``{"type", "params"}`` wire shape."""
    action = str(directive.get("type") or directive.get("kind") or "").strip()
    params: dict[str, Any] = {}
    raw_params = directive.get("params")
    if isinstance(raw_params, Mapping):
        params.update(dict(raw_params))
    for key, value in directive.items():
        if key in ("type", "kind", "params"):
            continue
        params[str(key)] = value
    payload: dict[str, Any] = {"type": action}
    if params:
        payload["params"] = params
    return payload


@dataclass(frozen=True)
class SlotSpec:
    """One typed slot a skill accepts."""

    name: str
    type: str
    required: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "type": self.type, "required": self.required}


@dataclass(frozen=True)
class SkillManifest:
    """The tool manifest: description is mandatory, exactly like an Alice scenario."""

    name: str
    description: str
    accepted_intents: tuple[str, ...]
    data_sources: tuple[str, ...] = ()
    handler: str = ""
    requires_commit: tuple[str, ...] = ()
    slots: tuple[SlotSpec, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        if not self.description.strip():
            raise ValueError(f"skill {self.name!r} has an empty description")
        return {
            "name": self.name,
            "description": self.description,
            "acceptedIntents": list(self.accepted_intents),
            "dataSources": list(self.data_sources),
            "handler": self.handler,
            "requiresCommit": list(self.requires_commit),
            "slots": [slot.as_dict() for slot in self.slots],
        }


@dataclass
class Reply:
    """One turn's answer, in the three channels."""

    speech: str
    display_text: str = ""
    ok: bool = True
    intent: str = ""
    skill: str = ""
    language: str = "en"
    data: dict[str, Any] = field(default_factory=dict)
    directives: list[dict[str, Any]] = field(default_factory=list)
    suggestions: tuple[str, ...] = ()
    needs_slot: str = ""
    plan: dict[str, Any] | None = None
    #: The table channel — ``{"columns": [...], "rows": [[...]]}`` — the same facts
    #: ``display_text`` states, rendered for terminals and list surfaces.
    table: dict[str, Any] | None = None
    #: The machine payload (already the ``data`` shape when omitted).
    json: Any = None

    @property
    def text(self) -> str:
        """Alias for :attr:`speech` (the transcript/CLI friendly name)."""
        return self.speech

    def written(self) -> str:
        """What a screen shows: ``display_text`` when set, else the spoken line."""
        return self.display_text or self.speech

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": ANSWER_SCHEMA_VERSION,
            "ok": self.ok,
            "speech": self.speech,
            "display_text": self.written(),
            "intent": self.intent,
            "skill": self.skill,
            "language": self.language,
            "data": self.data,
            "directives": [
                wire_directive(item) for item in self.directives if isinstance(item, dict)
            ],
            "suggestions": list(self.suggestions),
            "table": self.table,
            # Same rule as core Answer.as_dict: an omitted machine payload is `data`.
            "json": self.json if self.json is not None else dict(self.data),
        }
        if self.needs_slot:
            payload["needs_slot"] = self.needs_slot
        if self.plan is not None:
            payload["plan"] = self.plan
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Reply":
        return cls(
            speech=str(payload.get("speech") or payload.get("text") or ""),
            display_text=str(payload.get("display_text") or ""),
            ok=bool(payload.get("ok", True)),
            intent=str(payload.get("intent") or ""),
            skill=str(payload.get("skill") or ""),
            language=str(payload.get("language") or "en"),
            data=dict(payload.get("data") or {}),
            directives=[item for item in payload.get("directives") or [] if isinstance(item, dict)],
            suggestions=tuple(str(item) for item in payload.get("suggestions") or ()),
            needs_slot=str(payload.get("needs_slot") or ""),
            plan=payload.get("plan") if isinstance(payload.get("plan"), dict) else None,
            table=payload.get("table") if isinstance(payload.get("table"), dict) else None,
            json=payload.get("json"),
        )


@dataclass
class SkillContext:
    """Everything a skill may use for one turn."""

    language: str
    config: Any = None
    home: Any = None
    timers: Any = None
    alarms: Any = None
    resolver: Any = None
    persona: Any = None
    profile: Any = None
    session: Any = None
    resolved: SlotResolution = field(default_factory=SlotResolution)
    #: One id per spoken turn; a retry carries the same one.
    turn_id: str = ""
    #: The speaker this turn came from ("" at the owner's own terminal).
    device_id: str = ""
    #: The language that was spoken, which may differ from the reply language.
    spoken_language: str = ""
    #: What this speaker may do; ``None`` at the owner's own terminal.
    allow: tuple[str, ...] | None = None
    chat_model: str = ""
    cloud_chat: bool = False
    #: ``runner(argv, timeout, stdin_text)`` — the only way a skill reaches NAVIG.
    runner: Any = None
    journal: Any = None
    outbox: Any = None
    player: Any = None
    ai: Any = None

    def now(self) -> datetime:
        return datetime.now().astimezone()

    def t(self, key: str, **values: Any) -> str:
        return i18n.t(key, self.language, **values)

    @property
    def language_code(self) -> str:
        return i18n.normalise_language(self.language)


class VoiceSkill(ABC):
    """One capability, declared once."""

    manifest: SkillManifest

    @property
    def name(self) -> str:
        return self.manifest.name

    def as_dict(self) -> dict[str, Any]:
        return self.manifest.as_dict()

    def handle(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        """Answer a read-only intent (or the unknown fallback)."""
        raise NotImplementedError(f"{self.name} has no read-only handler")

    def propose(self, parsed: Parsed, ctx: SkillContext) -> plans.Proposal | None:
        """Pure planning phase for a state-changing intent; ``None`` means read-only."""
        return None

    def commit(self, proposal: plans.Proposal, ctx: SkillContext) -> Reply:
        """Effectful phase. Must be idempotent on the plan token (the store guarantees one run)."""
        raise NotImplementedError(f"{self.name} cannot commit")


class SkillRegistry:
    """Every registered skill, plus the intent → skill routing table."""

    def __init__(self) -> None:
        self._skills: dict[str, VoiceSkill] = {}
        self._intents: dict[str, VoiceSkill] = {}

    def register(self, skill: VoiceSkill) -> VoiceSkill:
        if skill.name in self._skills:
            raise ValueError(f"skill {skill.name!r} is already registered")
        self._skills[skill.name] = skill
        for intent in skill.manifest.accepted_intents:
            if intent in self._intents:
                raise ValueError(
                    f"intent {intent!r} is claimed by {self._intents[intent].name!r} and "
                    f"{skill.name!r}"
                )
            self._intents[intent] = skill
        return skill

    def get(self, name: str) -> VoiceSkill | None:
        return self._skills.get(str(name))

    def for_intent(self, intent: str) -> VoiceSkill | None:
        return self._intents.get(str(intent))

    def all(self) -> tuple[VoiceSkill, ...]:
        return tuple(self._skills.values())

    def intents(self) -> tuple[str, ...]:
        return tuple(self._intents)

    def manifests(self) -> list[dict[str, Any]]:
        return [skill.as_dict() for skill in self._skills.values()]
