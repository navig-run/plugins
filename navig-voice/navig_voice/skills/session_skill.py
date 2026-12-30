"""The ``session`` skill: the reply language of this conversation, and a plain "stop"."""

from __future__ import annotations

from navig_voice import i18n
from navig_voice.nlu import Parsed
from navig_voice.skills.base import Reply, SkillContext, SkillManifest, SlotSpec, VoiceSkill


class SessionSkill(VoiceSkill):
    """Switch the reply language, or stop, without touching any setting."""

    manifest = SkillManifest(
        name="session",
        description=("Answer in English, French or Russian from now on, until asked to switch again; "
                     "'stop' ends the music or the question being asked."),
        accepted_intents=("session.language", "session.stop"),
        handler="navig_voice.skills.session_skill:SessionSkill",
        slots=(SlotSpec("language", "enum", True),),
    )

    def handle(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        if parsed.intent == "session.stop":
            return self._stop(parsed, ctx)
        language = i18n.normalise_language(str(parsed.slot("language", "")))
        ctx.session.reply_language = language
        text = i18n.t("language_switched", language)
        return Reply(speech=text, display_text=text, intent=parsed.intent, skill=self.name,
                     language=language, data={"language": language})

    def _stop(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        """Always allowed: a speaker must obey "stop" whatever else it may do."""
        if ctx.player is not None and ctx.player.title:
            if parsed.slot("music"):  # "cancel" and "never mind" only leave a question
                ctx.player.stop()
        elif parsed.slot("music") and (ctx.allow is None or "media" in ctx.allow):
            from navig_voice.skills.media import MediaSkill  # noqa: PLC0415

            MediaSkill().pause_music(ctx)
        text = ctx.t("turn_stopped")
        return Reply(speech=text, display_text=text, intent=parsed.intent, skill=self.name,
                     language=ctx.language_code)


__all__ = ["SessionSkill"]
