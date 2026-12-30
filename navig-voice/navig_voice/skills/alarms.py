"""The ``alarms`` skill: one-shot and daily alarms.

Alarms are durable (``~/.navig/voice/alarms.json``) and announced by the listen
loop, or by ``navig assistant alarms check`` from cron. As with timers, they are
reversible and local, so they commit immediately rather than asking for a
confirmation plan.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from navig_voice import i18n, nlu
from navig_voice.alarms import PastTime
from navig_voice.nlu import Parsed
from navig_voice.skills.base import Reply, SkillContext, SkillManifest, SlotSpec, VoiceSkill


class AlarmSkill(VoiceSkill):
    """Wake-up alarms: one-shot or every day."""

    manifest = SkillManifest(
        name="alarms",
        description=(
            "Set, list and cancel alarms. 'set an alarm for 7:30', 'wake me at seven', "
            "'on Monday at 8', 'every day at 6:45', 'cancel my alarms'. Alarms persist across restarts and "
            "are announced when they fire."
        ),
        accepted_intents=("alarms.set", "alarms.list", "alarms.cancel"),
        data_sources=("~/.navig/voice/alarms.json",),
        handler="navig_voice.skills.alarms:AlarmSkill",
        slots=(SlotSpec("time", "time"), SlotSpec("label", "text")),
    )

    def handle(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        if parsed.intent == "alarms.set":
            return self._set(parsed, ctx)
        if parsed.intent == "alarms.list":
            return self._list(ctx)
        return self._cancel(parsed, ctx)

    def _set(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        said = parsed.slot("time")
        if said == "":
            text = ctx.t("alarms_when")
            return Reply(speech=text, display_text=text, intent=parsed.intent, skill=self.name,
                         language=ctx.language_code, needs_slot="time")
        if said:
            when = nlu.parse_when(said)
            if when is None:
                text = ctx.t("alarms_invalid")
                return Reply(ok=False, speech=text, display_text=text, intent=parsed.intent, skill=self.name,
                             language=ctx.language_code)
            hour, minute, repeat = when.hour, when.minute, "daily" if when.daily else "once"
            days, weekday = when.days, when.weekday
        else:
            hour, minute = int(parsed.slot("hour") or 0), int(parsed.slot("minute") or 0)
            repeat = str(parsed.slot("repeat") or "once")
            days, weekday = parsed.slot("days"), parsed.slot("weekday")
        label = nlu.clean_label(str(parsed.slot("label") or "")) or ctx.t("alarm_default")
        try:
            alarm = ctx.alarms.set(hour, minute, repeat=repeat, label=label, days=days, weekday=weekday,
                                   language=ctx.language_code)
        except ValueError as exc:
            text = ctx.t("alarms_past" if isinstance(exc, PastTime) else "alarms_invalid")
            return Reply(
                ok=False,
                speech=text,
                display_text=text,
                intent=parsed.intent,
                skill=self.name,
                language=ctx.language_code,
            )
        time_text = i18n.format_clock(hour, minute, ctx.language_code)
        repeat_text = i18n.alarm_day(repeat, days, weekday, ctx.language_code)
        speech = ctx.t("alarms_set", time=time_text, repeat=repeat_text)
        return Reply(
            speech=speech,
            display_text=f"{label}: {time_text}{repeat_text}",
            intent=parsed.intent,
            skill=self.name,
            language=ctx.language_code,
            data={"alarm": alarm.as_dict()},
            suggestions=("what alarms are set",),
        )

    def _list(self, ctx: SkillContext) -> Reply:
        alarms = ctx.alarms.list()
        if not alarms:
            text = ctx.t("alarms_none")
            return Reply(
                speech=text,
                display_text=text,
                intent="alarms.list",
                skill=self.name,
                language=ctx.language_code,
                data={"alarms": []},
            )
        entries = [
            ctx.t(
                "alarms_entry",
                label=alarm.label,
                time=i18n.format_clock(*alarm.time_tuple(), language=ctx.language_code) + self._day(alarm, ctx),
            )
            for alarm in alarms
        ]
        speech = f"{ctx.t('alarms_heading')} {' '.join(entries)}"
        return Reply(
            speech=speech,
            display_text="\n".join(entries),
            intent="alarms.list",
            skill=self.name,
            language=ctx.language_code,
            data={"alarms": [alarm.as_dict() for alarm in alarms]},
        )

    @staticmethod
    def _day(alarm: Any, ctx: SkillContext) -> str:
        """" tomorrow", " on Monday" or " every day"; nothing for later today."""
        if alarm.repeat == "daily" or alarm.due is None:
            return i18n.alarm_day(alarm.repeat, None, None, ctx.language_code)
        days = (alarm.due.date() - ctx.alarms.clock().date()).days
        return i18n.alarm_day("once", days if days in (1, 2) else None, alarm.due.weekday() if days > 2 else None,
                              ctx.language_code)

    def _cancel(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        which = nlu.reminder_text(str(parsed.slot("which") or ""))
        clock = nlu.parse_clock(which)  # "cancel the 7:30 alarm"
        cancelled = ctx.alarms.cancel(which)
        if not cancelled and clock is not None:
            cancelled = ctx.alarms.cancel(f"{clock[0]:02d}:{clock[1]:02d}")
        if not cancelled:
            text = ctx.t("alarms_cancel_none")
            return Reply(
                ok=False,
                speech=text,
                display_text=text,
                intent=parsed.intent,
                skill=self.name,
                language=ctx.language_code,
                data={"cancelled": []},
            )
        text = ctx.t("alarms_cancelled", count=len(cancelled))
        return Reply(
            speech=text,
            display_text="\n".join(alarm.label for alarm in cancelled),
            intent=parsed.intent,
            skill=self.name,
            language=ctx.language_code,
            data={"cancelled": [alarm.as_dict() for alarm in cancelled]},
        )


def due_replies(alarms: Any, language: str, now: datetime | None = None) -> list[Reply]:
    """Announcements for every alarm that fired (used by the listen loop)."""
    replies: list[Reply] = []
    for alarm in alarms.pop_due(now):
        spoken = alarm.language or language  # it may fire after a restart
        time_text = i18n.format_clock(*alarm.time_tuple(), language=spoken)
        plain = alarm.label in i18n.every("alarm_default")
        speech = i18n.t("alarms_due_plain" if plain else "alarms_due", spoken, label=alarm.label, time=time_text)
        replies.append(
            Reply(
                speech=speech,
                display_text=speech,
                intent="alarms.due",
                skill="alarms",
                language=spoken,
                data={"alarm": alarm.as_dict()},
            )
        )
    return replies
