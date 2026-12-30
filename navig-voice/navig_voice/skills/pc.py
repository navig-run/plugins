"""The ``pc`` skill: a short list of typed actions on this computer.

There is no "run a command" here and no way to add one by voice: an app that is not in
:data:`navig_voice.phrases.APPS` is refused. Each action is confirmed by looking at the
result — NAVIG reports that OBS runs — before the assistant claims it happened.
"""

from __future__ import annotations

import platform
import re
from typing import Any

from navig_voice import nlu, plans
from navig_voice.home import failure_detail, json_payload
from navig_voice.nlu import Parsed
from navig_voice.skills.base import Reply, SkillContext, SkillManifest, SlotSpec, VoiceSkill

_THIS = re.compile(r"^(?:pc|computer|laptop|this computer|пк|компьютер\w*|ordinateur|ordi)$")
LAUNCH_TIMEOUT = 45.0


class PcSkill(VoiceSkill):
    """Open an allowlisted app, set the volume, report status."""

    manifest = SkillManifest(
        name="pc",
        description=(
            "Open OBS Studio, set the system volume or say whether OBS runs, on the computer "
            "the assistant runs on. Any other app or command is refused."
        ),
        accepted_intents=("pc.open", "pc.volume", "pc.status"),
        data_sources=("navig obs", "navig ahk"),
        handler="navig_voice.skills.pc:PcSkill",
        requires_commit=("pc.open", "pc.volume"),
        slots=(SlotSpec("app", "enum"), SlotSpec("level", "number"), SlotSpec("host", "text")),
    )

    def _reply(self, ctx: SkillContext, intent: str, key: str, *, ok: bool = True,
               data: dict[str, Any] | None = None, **values: Any) -> Reply:
        text = ctx.t(key, **values)
        return Reply(speech=text, display_text=text, ok=ok, intent=intent, skill=self.name,
                     language=ctx.language_code, data=data or {})

    def _elsewhere(self, parsed: Parsed, ctx: SkillContext) -> Reply | None:
        """A named computer that is not this one is out of reach, and we say so."""
        host = str(parsed.slot("host", "") or "")
        folded = nlu.fold(host).strip()
        mine = {nlu.fold(platform.node()), nlu.fold(getattr(ctx.config, "pc_name", "") or "")} - {""}
        if not folded or _THIS.match(folded) or folded in mine:
            return None
        if folded.startswith("нейрон") and "neuron" in mine:
            return None
        return self._reply(ctx, parsed.intent, "pc_other_host", ok=False, data={"host": host}, host=host)

    def handle(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        away = self._elsewhere(parsed, ctx)
        if away is not None:
            return away
        if parsed.intent == "pc.open":
            return self._reply(ctx, parsed.intent, "pc_not_allowed", ok=False,
                               app=parsed.slot("app_name", ""))
        running, detail = self._obs_running(ctx)
        if running is None:
            return self._reply(ctx, parsed.intent, "pc_failed", ok=False, reason=detail)
        return self._reply(ctx, parsed.intent, "obs_running" if running else "obs_not_running",
                           data={"running": running})

    def propose(self, parsed: Parsed, ctx: SkillContext) -> plans.Proposal | None:
        if parsed.intent == "pc.status" or self._elsewhere(parsed, ctx) is not None:
            return None
        if parsed.intent == "pc.open" and not parsed.slot("app"):
            return None
        data = {"app": parsed.slot("app"), "level": parsed.slot("level")}
        speech = ctx.t("obs_opening") if parsed.intent == "pc.open" else ctx.t("pc_volume_set", level=data["level"])
        return plans.Proposal(skill=self.name, intent=parsed.intent, language=ctx.language_code,
                              speech=speech, data=data)

    def commit(self, proposal: plans.Proposal, ctx: SkillContext) -> Reply:
        if proposal.intent == "pc.volume":
            level = int(proposal.data["level"])
            result = ctx.runner([ctx.config.navig_bin, "ahk", "volume", str(level)], 20.0, None)
            if not result.ok:
                return self._reply(ctx, proposal.intent, "pc_failed", ok=False,
                                   reason=failure_detail(result, "navig ahk volume"))
            return self._reply(ctx, proposal.intent, "pc_volume_set", level=level)
        result = ctx.runner([ctx.config.navig_bin, "obs", "launch", "--json"], LAUNCH_TIMEOUT, None)
        body = json_payload(result)
        body = body if isinstance(body, dict) else {}
        if not body.get("running"):
            return self._reply(ctx, proposal.intent, "pc_failed", ok=False,
                               reason=failure_detail(result, "navig obs launch"))
        key = "obs_already_open" if body.get("already_running") else "obs_opened"
        return self._reply(ctx, proposal.intent, key, data={"running": True})

    def _obs_running(self, ctx: SkillContext) -> tuple[bool | None, str]:
        result = ctx.runner([ctx.config.navig_bin, "obs", "launch", "--check", "--json"], 20.0, None)
        body = json_payload(result)
        if not isinstance(body, dict) or "running" not in body:
            return None, failure_detail(result, "navig obs")
        return bool(body["running"]), ""


__all__ = ["PcSkill"]
