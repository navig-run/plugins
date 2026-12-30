"""The ``time`` skill: the clock and the date, spoken in the active language."""

from __future__ import annotations

from navig_voice import i18n
from navig_voice.nlu import Parsed
from navig_voice.skills.base import Reply, SkillContext, SkillManifest, VoiceSkill


class TimeSkill(VoiceSkill):
    """Tell the time or the date."""

    manifest = SkillManifest(
        name="time",
        description="Tell the current time or date, formatted for the active language.",
        accepted_intents=("time",),
        data_sources=(),
        handler="navig_voice.skills.time_skill:TimeSkill",
    )

    def handle(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        now = ctx.now()
        kind = str(parsed.slot("kind") or "time")
        if kind == "date":
            date_text = i18n.format_date(now, ctx.language_code)
            speech = ctx.t("time_date", date=date_text)
            data = {"kind": "date", "date": now.date().isoformat()}
        else:
            clock = i18n.format_clock(now.hour, now.minute, ctx.language_code)
            speech = ctx.t("time_now", time=clock)
            data = {"kind": "time", "iso": now.isoformat(timespec="seconds")}
        return Reply(
            speech=speech,
            display_text=speech,
            intent="time",
            skill=self.name,
            language=ctx.language_code,
            data=data,
        )
