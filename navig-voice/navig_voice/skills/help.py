"""The ``help`` skill: what the voice can do, and the unknown-intent fallback.

The fallback is deliberately useful — it names real examples in the user's
language instead of a dead end, the same rule as an Alice scenario's mandatory
"can I answer at all" fallback.
"""

from __future__ import annotations

from navig_voice import i18n
from navig_voice.nlu import Parsed
from navig_voice.skills.base import Reply, SkillContext, SkillManifest, VoiceSkill


class HelpSkill(VoiceSkill):
    """Help text and the fallback when no rule matched."""

    manifest = SkillManifest(
        name="help",
        description=(
            "Explain what the local voice stack can do and give example phrases; also the "
            "fallback answer when no intent rule matched (never a silent dead end)."
        ),
        accepted_intents=("help", "unknown"),
        data_sources=(),
        handler="navig_voice.skills.help:HelpSkill",
    )

    def handle(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        lang = ctx.language_code
        if ctx.allow is not None:  # a speaker only promises what it may do
            speech = ctx.t("help_speaker" if parsed.intent == "help" else "unknown_speaker",
                           examples="; ".join(i18n.speaker_examples(lang, ctx.allow)))
            return Reply(speech=speech, display_text=speech, ok=True, intent=parsed.intent, skill=self.name,
                         language=lang, data={"matched": parsed.intent == "help"})
        if parsed.intent == "help":
            speech = ctx.t(
                "help",
                examples=ctx.t("unknown_hint", examples=i18n.examples(lang, limit=5)),
            )
            return Reply(
                speech=speech,
                display_text=speech,
                intent="help",
                skill=self.name,
                language=lang,
                suggestions=i18n.EXAMPLES[lang][:4],
            )
        said = parsed.raw.strip() or parsed.normalized or "..."
        speech = ctx.t(
            "unknown",
            text=said,
            examples=ctx.t("unknown_hint", examples=i18n.examples(lang)),
        )
        return Reply(
            speech=speech,
            display_text=speech,
            intent="unknown",
            skill=self.name,
            language=lang,
            data={"matched": False, "text": said},
            suggestions=i18n.EXAMPLES[lang][:3],
        )
