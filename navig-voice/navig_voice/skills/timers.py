"""The ``timers`` skill: set, list and cancel countdown timers.

Timers are durable (``~/.navig/voice/timers.json``) but not destructive, so they
commit immediately instead of going through a confirmation plan. The listen loop
asks :func:`due_replies` after every turn and speaks whatever fired.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from navig_voice import i18n, nlu
from navig_voice.nlu import Parsed
from navig_voice.skills.base import Reply, SkillContext, SkillManifest, SlotSpec, VoiceSkill


class TimerSkill(VoiceSkill):
    """Countdown timers that survive a restart."""

    manifest = SkillManifest(
        name="timers",
        description=(
            "Set, list and cancel countdown timers. 'set a timer for 5 minutes', 'what "
            "timers are running', 'cancel the tea timer'. Timers persist across restarts "
            "and are announced when they fire."
        ),
        accepted_intents=("timers.set", "timers.list", "timers.cancel"),
        data_sources=("~/.navig/voice/timers.json",),
        handler="navig_voice.skills.timers:TimerSkill",
        slots=(SlotSpec("duration", "duration"), SlotSpec("label", "text")),
    )

    def handle(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        if parsed.intent == "timers.set":
            return self._set(parsed, ctx)
        if parsed.slot("reminders"):
            return self._reminders(parsed, ctx)
        if parsed.intent == "timers.list":
            return self._list(ctx)
        return self._cancel(parsed, ctx)

    def _set(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        said = parsed.slot("duration")
        if said == "":
            text = ctx.t("timers_how_long")
            return Reply(speech=text, display_text=text, intent=parsed.intent, skill=self.name,
                         language=ctx.language_code, needs_slot="duration")
        seconds = nlu.parse_duration(said) or 0 if said else int(parsed.slot("seconds") or 0)
        label = nlu.clean_label(str(parsed.slot("label") or "")) or ctx.t("timer_default")
        try:
            timer = ctx.timers.set(seconds, label, language=ctx.language_code)
        except ValueError:
            text = ctx.t("timers_invalid")
            return Reply(
                ok=False,
                speech=text,
                display_text=text,
                intent=parsed.intent,
                skill=self.name,
                language=ctx.language_code,
            )
        duration = i18n.format_duration(seconds, ctx.language_code)
        speech = ctx.t("timers_set", duration=duration)
        return Reply(
            speech=speech,
            display_text=f"{label}: {duration}",
            intent=parsed.intent,
            skill=self.name,
            language=ctx.language_code,
            data={"timer": timer.as_dict()},
            suggestions=("what timers are running",),
        )

    def _reminders(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        """Timers and alarms that carry a text: what "remind me to …" made."""
        cancel = parsed.intent == "timers.cancel"
        which = nlu.fold(str(parsed.slot("which") or ""))
        moment = ctx.timers.now()
        timers = [t for t in ctx.timers.list()
                  if t.label not in i18n.every("timer_default") and which in nlu.fold(t.label)]
        alarms = [a for a in ctx.alarms.list()
                  if a.label not in i18n.every("alarm_default") and which in nlu.fold(a.label)]
        names = [*(t.label for t in timers), *(a.label for a in alarms)]
        if cancel and len(names) > 1 and parsed.slot("reminders") == "one":
            text = ctx.t("reminders_which", names=", ".join(names))
            return Reply(speech=text, display_text=text, skill=self.name, intent=parsed.intent,
                         language=ctx.language_code, data={"reminders": names}, needs_slot="which")
        if not names:
            text = ctx.t("reminders_none")
        elif cancel:
            for timer in timers:
                ctx.timers.cancel(timer.id)
            for alarm in alarms:
                ctx.alarms.cancel(alarm.id)
            text = ctx.t("reminders_cancelled", names=", ".join(names))
        else:
            text = " ".join([
                *(ctx.t("timers_entry", label=t.label,
                        remaining=i18n.format_duration(t.remaining(moment), ctx.language_code)) for t in timers),
                *(ctx.t("alarms_entry", label=a.label,
                        time=i18n.format_clock(*a.time_tuple(), language=ctx.language_code)) for a in alarms),
            ])
        return Reply(speech=text, display_text=text, ok=bool(names) or not cancel, skill=self.name,
                     intent=parsed.intent, language=ctx.language_code,
                     data={"reminders": names})

    def _list(self, ctx: SkillContext) -> Reply:
        timers = ctx.timers.list()
        if not timers:
            text = ctx.t("timers_none")
            return Reply(
                speech=text,
                display_text=text,
                intent="timers.list",
                skill=self.name,
                language=ctx.language_code,
                data={"timers": []},
            )
        moment = ctx.timers.now()
        entries = [
            ctx.t(
                "timers_entry",
                label=timer.label,
                remaining=i18n.format_duration(timer.remaining(moment), ctx.language_code),
            )
            for timer in timers
        ]
        speech = f"{ctx.t('timers_heading')} {' '.join(entries)}"
        return Reply(
            speech=speech,
            display_text="\n".join(entries),
            intent="timers.list",
            skill=self.name,
            language=ctx.language_code,
            data={"timers": [timer.as_dict() for timer in timers]},
        )

    def _cancel(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        which = nlu.reminder_text(str(parsed.slot("which") or ""))
        cancelled = ctx.timers.cancel(which)
        if not cancelled and (seconds := nlu.parse_duration(which)):  # "cancel the 10 minute timer"
            cancelled = [gone for timer in ctx.timers.list() if timer.seconds == seconds
                         for gone in ctx.timers.cancel(timer.id)]
        if not cancelled:
            text = ctx.t("timers_cancel_none")
            return Reply(
                ok=False,
                speech=text,
                display_text=text,
                intent=parsed.intent,
                skill=self.name,
                language=ctx.language_code,
                data={"cancelled": []},
            )
        text = ctx.t("timers_cancelled", count=len(cancelled))
        return Reply(
            speech=text,
            display_text="\n".join(timer.label for timer in cancelled),
            intent=parsed.intent,
            skill=self.name,
            language=ctx.language_code,
            data={"cancelled": [timer.as_dict() for timer in cancelled]},
        )


def due_replies(timers: Any, language: str, now: datetime | None = None) -> list[Reply]:
    """Announcements for every timer that came due (used by the listen loop)."""
    replies: list[Reply] = []
    for timer in timers.pop_due(now):
        spoken = timer.language or language  # it may fire after a restart
        plain = timer.label in i18n.every("timer_default")
        speech = i18n.t("timers_due_plain" if plain else "timers_due", spoken, label=timer.label)
        replies.append(
            Reply(
                speech=speech,
                display_text=speech,
                intent="timers.due",
                skill="timers",
                language=spoken,
                data={"timer": timer.as_dict()},
            )
        )
    return replies
