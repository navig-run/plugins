"""The ``persona`` skill: identity, greeting, thanks, and the one profile write.

The persona lines come from :mod:`navig_voice.persona` (i18n defaults plus an
optional ``persona.yaml``). The only durable write reachable from a spoken turn is
``call me …`` — an explicit intent that writes ``profile.json``; nothing else in
the conversation accumulates durable memory.
"""

from __future__ import annotations

from navig_voice import nlu
from navig_voice.nlu import Parsed
from navig_voice.skills.base import Reply, SkillContext, SkillManifest, SlotSpec, VoiceSkill


class PersonaSkill(VoiceSkill):
    """Who the voice is, and how it greets the owner."""

    manifest = SkillManifest(
        name="persona",
        description=(
            "Answer identity questions ('who are you'), greet the user by time of day, "
            "thank them, and remember an explicitly given name ('call me Alex') in the "
            "durable profile."
        ),
        accepted_intents=(
            "persona.identity",
            "persona.greet",
            "persona.thanks",
            "profile.set_name",
        ),
        data_sources=("~/.navig/voice/persona.yaml", "~/.navig/voice/profile.json"),
        handler="navig_voice.skills.persona:PersonaSkill",
        slots=(SlotSpec("name", "text"),),
    )

    def handle(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        lang = ctx.language_code
        persona = ctx.persona
        if parsed.intent == "persona.identity":
            speech = persona.identity(lang) if persona is not None else ""
            if not speech:
                speech = ctx.t("identity", name="NAVIG")
            return Reply(
                speech=speech,
                display_text=speech,
                intent=parsed.intent,
                skill=self.name,
                language=lang,
                data={"persona": persona.as_dict() if persona is not None else {}},
                suggestions=("what can you do", "home status"),
            )
        if parsed.intent == "persona.greet":
            name = self._profile_name(ctx)
            greeting = persona.greeting(lang, ctx.now().hour, name) if persona else ""
            if not greeting:
                greeting = ctx.t("greeting")
            speech = f"{greeting} {ctx.t('greeting_question')}".strip()
            return Reply(
                speech=speech,
                display_text=speech,
                intent=parsed.intent,
                skill=self.name,
                language=lang,
                data={"greeting": greeting, "name": name},
                suggestions=("home status", "what time is it"),
            )
        if parsed.intent == "persona.thanks":
            speech = ctx.t("thanks")
            return Reply(
                speech=speech,
                display_text=speech,
                intent=parsed.intent,
                skill=self.name,
                language=lang,
            )
        return self._set_name(parsed, ctx)

    def _profile_name(self, ctx: SkillContext) -> str:
        if ctx.profile is None:
            return ""
        try:
            return ctx.profile.load().name
        except Exception:  # noqa: BLE001 - a corrupt profile must not break a greeting
            return ""

    def _set_name(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        name = nlu.clean_label(str(parsed.slot("name") or ""))
        lang = ctx.language_code
        if not name:
            return Reply(
                speech=ctx.t("home_device_required"),
                display_text=ctx.t("home_device_required"),
                intent=parsed.intent,
                skill=self.name,
                language=lang,
                needs_slot="name",
            )
        if ctx.profile is None:
            text = ctx.t("state_error", detail="the profile store is unavailable")
            return Reply(
                ok=False,
                speech=text,
                display_text=text,
                intent=parsed.intent,
                skill=self.name,
                language=lang,
            )
        profile = ctx.profile.set_name(name)
        speech = ctx.t("profile_set_name", name=profile.name)
        return Reply(
            speech=speech,
            display_text=speech,
            intent=parsed.intent,
            skill=self.name,
            language=lang,
            data={"profile": profile.as_dict()},
        )
