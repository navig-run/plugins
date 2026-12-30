"""The ``home`` skill: devices, vacuum, climate and scenes through ``navig home``.

State-changing actions use the two-phase contract: :meth:`HomeSkill.propose` is
pure (it resolves the target and names what would happen), :meth:`HomeSkill.commit`
is the only half that touches the house. A **batch** — "turn off everything" — is
marked destructive, so the engine refuses to auto-commit it and returns a plan
plus a confirmation token instead.

The device slot is resolved to a canonical inventory id first
(:mod:`navig_voice.resolve`), and the raw phrase is kept as a fallback for an
inventory that is absent or ambiguous — ``navig home`` still resolves names itself.
"""

from __future__ import annotations

from typing import Any

from navig_voice import i18n, nlu
from navig_voice.home import failure_detail, one_line
from navig_voice.nlu import Parsed
from navig_voice.plans import Action, Proposal
from navig_voice.resolve import Entity
from navig_voice.skills.base import Reply, SkillContext, SkillManifest, SlotSpec, VoiceSkill

_VACUUM_SPOKEN = {
    "start": "vacuum_start",
    "pause": "vacuum_pause",
    "stop": "vacuum_stop",
    "dock": "vacuum_dock",
    "spot": "vacuum_spot",
    "locate": "vacuum_locate",
}

_ATTRIBUTE_KEYS = {
    "brightness": "attribute_brightness",
    "temp": "attribute_temp",
    "color": "attribute_color",
    "target_temp": "attribute_target_temp",
    "mode": "attribute_mode",
    "fan": "attribute_fan",
}


def _value_text(attribute: str, value: Any) -> str:
    """How a value is spoken: ``40%``, ``2700 K``, ``22°``, ``#ff8800``."""
    if attribute == "brightness":
        return f"{value}%"
    if attribute == "temp":
        return f"{value} K"
    if attribute == "target_temp":
        return f"{value}°"
    return str(value)


class HomeSkill(VoiceSkill):
    """Turn devices on/off, set attributes, drive the vacuum, set climate, run scenes."""

    manifest = SkillManifest(
        name="home",
        description=(
            "Control the home through navig home: turn a device on, off or toggle it, set "
            "brightness, colour or colour temperature, drive the robot vacuum, set climate "
            "temperature/mode/fan, and run a named scene. Batch power actions are "
            "destructive and require confirmation."
        ),
        accepted_intents=(
            "home.power",
            "home.set",
            "home.vacuum",
            "home.climate",
            "home.scene",
        ),
        data_sources=("navig home list --json", "navig home status --json"),
        handler="navig_voice.skills.home:HomeSkill",
        requires_commit=("home.power:batch", "home.set", "home.vacuum", "home.climate"),
        slots=(
            SlotSpec("device", "device"),
            SlotSpec("attribute", "enum"),
            SlotSpec("value", "number"),
            SlotSpec("action", "action"),
            SlotSpec("room", "room"),
        ),
    )

    # ── read-only half (never used for home intents, kept honest) ────────

    def handle(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        return Reply(
            ok=False,
            speech=ctx.t("empty_hearing"),
            intent=parsed.intent,
            skill=self.name,
            language=ctx.language_code,
        )

    # ── pure planning ────────────────────────────────────────────────────

    def propose(self, parsed: Parsed, ctx: SkillContext) -> Proposal | None:
        if ctx.home is None or not ctx.home.available():
            return self._blocked(parsed, ctx, "home_missing")
        if parsed.intent == "home.power":
            return self._propose_power(parsed, ctx)
        if parsed.intent == "home.set":
            return self._propose_set(parsed, ctx)
        if parsed.intent == "home.vacuum":
            return self._propose_vacuum(parsed, ctx)
        if parsed.intent == "home.climate":
            return self._propose_climate(parsed, ctx)
        if parsed.intent == "home.scene":
            return self._propose_scene(parsed, ctx)
        return None

    def _proposal(self, parsed: Parsed, ctx: SkillContext, **values: Any) -> Proposal:
        return Proposal(
            skill=self.name,
            intent=parsed.intent,
            language=ctx.language_code,
            speech=str(values.pop("speech", "")),
            display_text=str(values.pop("display_text", "")),
            actions=list(values.pop("actions", [])),
            destructive=bool(values.pop("destructive", False)),
            data=dict(values.pop("data", {})),
            needs_slot=str(values.pop("needs_slot", "")),
            suggestions=tuple(values.pop("suggestions", ())),
        )

    def _blocked(self, parsed: Parsed, ctx: SkillContext, key: str, **values: Any) -> Proposal:
        text = ctx.t(key, **values)
        return self._proposal(
            parsed,
            ctx,
            speech=text,
            display_text=text,
            data={"blocked": key},
        )

    def _target(self, ctx: SkillContext, raw: str) -> tuple[str, str, Entity | None]:
        """``(argv_device, display_name, entity)`` for one spoken device phrase."""
        entity = ctx.resolved.device if ctx.resolved is not None else None
        if entity is not None and entity.matched:
            return entity.id or entity.name or raw, entity.name or entity.id or raw, entity
        return raw, raw, entity

    def _propose_power(self, parsed: Parsed, ctx: SkillContext) -> Proposal:
        action = str(parsed.slot("action", "on") or "on").lower()
        if action not in ("on", "off", "toggle"):
            action = "on"
        resolved = ctx.resolved
        if resolved is not None and resolved.batch:
            return self._propose_batch(parsed, ctx, action)
        query = str(parsed.slot("device", "") or "").strip()
        if not query:
            return self._proposal(
                parsed,
                ctx,
                speech=ctx.t("home_device_required"),
                display_text=ctx.t("home_device_required"),
                needs_slot="device",
                data={"action": action},
            )
        device, name, entity = self._target(ctx, query)
        speech = ctx.t(f"home_will_{action}", device=name)
        return self._proposal(
            parsed,
            ctx,
            speech=speech,
            display_text=f"{name}: {action}",
            actions=[Action("power", {"device": device, "action": action}, target=device)],
            data={
                "action": action,
                "device_query": query,
                "device": entity.as_dict() if entity is not None else {"query": query},
            },
            suggestions=(f"turn {action} the {name}",),
        )

    def _propose_batch(self, parsed: Parsed, ctx: SkillContext, action: str) -> Proposal:
        resolved = ctx.resolved
        devices = list(resolved.devices) if resolved is not None else []
        if not devices:
            return self._blocked(parsed, ctx, "scope_none")
        names = ", ".join(entity.label() for entity in devices[:8])
        action_word = ctx.t(f"batch_action_{action}")
        speech = ctx.t("batch_plan", action=action_word, count=len(devices), devices=names)
        display = "\n".join(f"{entity.label()}: {action}" for entity in devices)
        actions = [
            Action(
                "power",
                {"device": entity.id or entity.label(), "action": action},
                target=entity.id,
            )
            for entity in devices
        ]
        return self._proposal(
            parsed,
            ctx,
            speech=speech,
            display_text=display,
            actions=actions,
            destructive=True,
            data={
                "scope": "batch",
                "action": action,
                "devices": [entity.as_dict() for entity in devices],
            },
        )

    def _propose_set(self, parsed: Parsed, ctx: SkillContext) -> Proposal:
        query = str(parsed.slot("device", "") or "").strip()
        if not query:
            return self._proposal(
                parsed,
                ctx,
                speech=ctx.t("home_device_required"),
                display_text=ctx.t("home_device_required"),
                needs_slot="device",
                data={"attribute": parsed.slot("attribute")},
            )
        attribute = str(parsed.slot("attribute", "brightness") or "brightness")
        value = parsed.slot("value")
        device, name, entity = self._target(ctx, query)
        attribute_key = _ATTRIBUTE_KEYS.get(attribute, "attribute_brightness")
        value_text = _value_text(attribute, value)
        speech = ctx.t(
            "home_will_set",
            device=name,
            attribute=ctx.t(attribute_key),
            value=value_text,
        )
        return self._proposal(
            parsed,
            ctx,
            speech=speech,
            display_text=f"{name}: {attribute} = {value_text}",
            actions=[
                Action("set", {"device": device, "assignment": f"{attribute}={value}"},
                       target=device)
            ],
            data={
                "attribute": attribute,
                "value": value,
                "device_query": query,
                "device": entity.as_dict() if entity is not None else {"query": query},
            },
        )

    def _propose_vacuum(self, parsed: Parsed, ctx: SkillContext) -> Proposal:
        action = str(parsed.slot("action", "start") or "start").lower()
        if action not in _VACUUM_SPOKEN:
            action = "start"
        query = str(parsed.slot("device", "") or "").strip()
        if query:
            device, name, entity = self._target(ctx, query)
        else:
            device = str(ctx.home.find_vacuum()) if ctx.home is not None else ""
            if not device:
                return self._blocked(parsed, ctx, "home_no_vacuum")
            entity = None
        action_word = ctx.t(_VACUUM_SPOKEN[action])
        speech = ctx.t("home_will_vacuum", action=action_word)
        return self._proposal(
            parsed,
            ctx,
            speech=speech,
            display_text=f"vacuum: {action}",
            actions=[Action("vacuum", {"device": device, "action": action}, target=device)],
            data={
                "action": action,
                "device_query": query,
                "device": entity.as_dict() if entity is not None else {"id": device},
            },
        )

    def _propose_climate(self, parsed: Parsed, ctx: SkillContext) -> Proposal:
        query = str(parsed.slot("device", "") or "").strip()
        if not query:
            return self._proposal(
                parsed,
                ctx,
                speech=ctx.t("home_device_required"),
                display_text=ctx.t("home_device_required"),
                needs_slot="device",
                data={"action": parsed.slot("action")},
            )
        action = str(parsed.slot("action", "temp") or "temp")
        value = parsed.slot("value")
        attribute = "target_temp" if action == "temp" else action
        device, name, entity = self._target(ctx, query)
        attribute_key = _ATTRIBUTE_KEYS.get(attribute, "attribute_target_temp")
        value_text = _value_text(attribute, value)
        speech = ctx.t(
            "home_will_climate",
            device=name,
            attribute=ctx.t(attribute_key),
            value=value_text,
        )
        return self._proposal(
            parsed,
            ctx,
            speech=speech,
            display_text=f"{name}: {attribute} = {value_text}",
            actions=[
                Action(
                    "climate",
                    {"device": device, "action": action, "value": value},
                    target=device,
                )
            ],
            data={
                "action": action,
                "value": value,
                "attribute": attribute,
                "device_query": query,
                "device": entity.as_dict() if entity is not None else {"query": query},
            },
        )

    def _propose_scene(self, parsed: Parsed, ctx: SkillContext) -> Proposal:
        scene = str(parsed.slot("scene", "") or "").strip()
        if not scene:
            return self._proposal(
                parsed,
                ctx,
                speech=ctx.t("home_device_required"),
                display_text=ctx.t("home_device_required"),
                needs_slot="scene",
            )
        speech = ctx.t("home_will_scene", scene=scene)
        return self._proposal(
            parsed,
            ctx,
            speech=speech,
            display_text=f"scene: {scene}",
            actions=[Action("scene", {"scene": scene}, target=scene)],
            data={"scene": scene},
        )

    # ── effectful half ───────────────────────────────────────────────────

    def commit(self, proposal: Proposal, ctx: SkillContext) -> Reply:
        blocked = str(proposal.data.get("blocked") or "")
        if blocked:
            return self._blocked_reply(proposal, ctx, blocked)
        if not proposal.actions:
            return Reply(
                ok=False,
                speech=ctx.t("empty_hearing"),
                display_text=ctx.t("empty_hearing"),
                intent=proposal.intent,
                skill=self.name,
                language=proposal.language,
            )
        if proposal.data.get("scope") == "batch":
            return self._commit_batch(proposal, ctx)
        results: list[dict[str, Any]] = []
        for action in proposal.actions:
            result, payload = self._run(action, ctx)
            results.append(
                {
                    "method": action.method,
                    "target": action.target,
                    "ok": result.ok,
                    "payload": payload if isinstance(payload, (dict, list)) else None,
                }
            )
            if not result.ok:
                return self._failure(proposal, ctx, action, result, results)
        return self._success(proposal, ctx, results)

    def _blocked_reply(self, proposal: Proposal, ctx: SkillContext, key: str) -> Reply:
        text = ctx.t(key)
        return Reply(
            ok=False,
            speech=text,
            display_text=text,
            intent=proposal.intent,
            skill=self.name,
            language=proposal.language,
            data=dict(proposal.data),
        )

    def _run(self, action: Action, ctx: SkillContext) -> tuple[Any, Any]:
        home = ctx.home
        args = action.args
        if action.method == "power":
            result = home.power(str(args.get("action") or "on"), str(args.get("device") or ""))
        elif action.method == "set":
            result = home.set_value(
                str(args.get("device") or ""), str(args.get("assignment") or "")
            )
        elif action.method == "vacuum":
            result = home.vacuum(str(args.get("action") or "start"), str(args.get("device") or ""))
        elif action.method == "climate":
            result = home.climate(
                str(args.get("device") or ""),
                str(args.get("action") or "temp"),
                str(args.get("value") or ""),
            )
        elif action.method == "scene":
            result = home.scene(str(args.get("scene") or ""))
        else:
            raise ValueError(f"unknown home action {action.method!r}")
        return result, home.payload(result)

    def _device_name(self, proposal: Proposal) -> str:
        device = proposal.data.get("device") if isinstance(proposal.data, dict) else None
        if isinstance(device, dict):
            return str(device.get("name") or device.get("id") or device.get("query") or "device")
        return str(proposal.data.get("device_query") or "device")

    def _success(
        self, proposal: Proposal, ctx: SkillContext, results: list[dict[str, Any]]
    ) -> Reply:
        data = dict(proposal.data)
        data["results"] = results
        payload = results[0].get("payload") if results else None
        if isinstance(payload, dict) and payload.get("provider"):
            data["provider"] = payload.get("provider")
        name = self._device_name(proposal)
        directives = [
            {"type": "highlight", "target": result.get("target") or name} for result in results
        ]
        if proposal.intent == "home.power":
            action = str(proposal.data.get("action") or "on")
            speech = ctx.t(f"home_{action}", device=name)
            display = f"{name}: {action}"
        elif proposal.intent == "home.set":
            attribute = str(proposal.data.get("attribute") or "brightness")
            value_text = _value_text(attribute, proposal.data.get("value"))
            attribute_key = _ATTRIBUTE_KEYS.get(attribute, "attribute_brightness")
            speech = ctx.t(
                "home_set", device=name, attribute=ctx.t(attribute_key), value=value_text
            )
            display = f"{name}: {attribute} = {value_text}"
        elif proposal.intent == "home.vacuum":
            action = str(proposal.data.get("action") or "start")
            speech = ctx.t("home_vacuum", action=ctx.t(_VACUUM_SPOKEN.get(action, "vacuum_start")))
            display = f"vacuum: {action}"
        elif proposal.intent == "home.climate":
            attribute = str(proposal.data.get("attribute") or "target_temp")
            value_text = _value_text(attribute, proposal.data.get("value"))
            attribute_key = _ATTRIBUTE_KEYS.get(attribute, "attribute_target_temp")
            speech = ctx.t(
                "home_climate",
                device=name,
                attribute=ctx.t(attribute_key),
                value=value_text,
            )
            display = f"{name}: {attribute} = {value_text}"
        else:
            scene = str(proposal.data.get("scene") or "scene")
            speech = ctx.t("home_scene", scene=scene)
            display = f"scene: {scene}"
            directives = [{"type": "open", "target": "home"}]
        return Reply(
            ok=True,
            speech=speech,
            display_text=display,
            intent=proposal.intent,
            skill=self.name,
            language=proposal.language,
            data=data,
            directives=directives,
        )

    def _failure(
        self,
        proposal: Proposal,
        ctx: SkillContext,
        action: Action,
        result: Any,
        results: list[dict[str, Any]],
    ) -> Reply:
        detail = failure_detail(result, "navig home")
        name = self._device_name(proposal)
        if proposal.intent == "home.power":
            what = ctx.t(f"action_turn_{action.args.get('action', 'on')}", device=name)
        elif proposal.intent == "home.set":
            what = ctx.t("action_set", device=name)
        elif proposal.intent == "home.vacuum":
            what = ctx.t("action_vacuum", action=ctx.t("vacuum_start"))
        elif proposal.intent == "home.climate":
            what = ctx.t("action_climate", device=name)
        else:
            what = ctx.t("action_scene", scene=str(proposal.data.get("scene") or "scene"))
        speech = ctx.t("home_failed", what=what, detail=detail)
        data = dict(proposal.data)
        data["results"] = results
        data["error"] = detail
        return Reply(
            ok=False,
            speech=speech,
            display_text=speech,
            intent=proposal.intent,
            skill=self.name,
            language=proposal.language,
            data=data,
        )

    def _commit_batch(self, proposal: Proposal, ctx: SkillContext) -> Reply:
        action = str(proposal.data.get("action") or "off")
        devices = [item for item in proposal.data.get("devices") or [] if isinstance(item, dict)]
        done = 0
        failures: list[tuple[str, str]] = []
        lines: list[str] = []
        results: list[dict[str, Any]] = []
        for item in devices:
            identifier = str(item.get("id") or item.get("name") or "")
            name = str(item.get("name") or identifier)
            result = ctx.home.power(action, identifier)
            results.append({"target": identifier, "ok": result.ok})
            if result.ok:
                done += 1
                lines.append(f"{name}: {action}")
            else:
                detail = failure_detail(result, "navig home")
                failures.append((name, detail))
                lines.append(f"{name}: failed — {one_line(detail, 120)}")
        speech = ctx.t("batch_result", done=done, total=len(devices))
        if failures:
            speech += ctx.t(
                "batch_failed",
                failed=len(failures),
                detail="; ".join(f"{name}: {detail}" for name, detail in failures[:2]),
            )
        return Reply(
            ok=not failures,
            speech=speech,
            display_text="\n".join(lines) or speech,
            intent=proposal.intent,
            skill=self.name,
            language=proposal.language,
            data={
                "scope": "batch",
                "action": action,
                "done": done,
                "total": len(devices),
                "failures": [{"device": name, "detail": detail} for name, detail in failures],
                "results": results,
            },
            directives=[
                {"type": "highlight", "target": item.get("id") or item.get("name") or ""}
                for item in devices
            ],
        )


def describe_target(query: str) -> str:
    """A display helper used by tests and diagnostics."""
    return nlu.clean_device(query) or i18n.t("home_device_required", "en")
