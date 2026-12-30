"""The ``status`` skill: one spoken line about the house.

Reads ``navig home status --json`` and reduces it to what is worth hearing: how
many devices exist, how many answer, and the vacuum/climate state when present.
The full per-device view goes to ``display_text`` and to ``data``, never into the
spoken sentence.
"""

from __future__ import annotations

from typing import Any

from navig_voice.home import failure_detail, one_line
from navig_voice.nlu import Parsed
from navig_voice.skills.base import Reply, SkillContext, SkillManifest, VoiceSkill

_ATTR_LABELS = ("brightness_pct", "color_temp_kelvin", "target_temp", "current_temp", "humidity")


def _attributes(row: dict[str, Any]) -> dict[str, Any]:
    state = row.get("state")
    if isinstance(state, dict):
        attributes = state.get("attributes")
        if isinstance(attributes, dict):
            return attributes
    return {}


def _state_line(row: dict[str, Any]) -> str:
    """A compact per-device state for display_text."""
    parts = [str(row.get("power") or "unknown")]
    attributes = _attributes(row)
    for key in _ATTR_LABELS:
        if attributes.get(key) is not None:
            parts.append(f"{key}={attributes[key]}")
    for key in ("mode", "fan", "status", "state"):
        if isinstance(attributes.get(key), str) and attributes[key].strip():
            parts.append(str(attributes[key]))
    return " · ".join(parts)


class StatusSkill(VoiceSkill):
    """The home status in one line."""

    manifest = SkillManifest(
        name="status",
        description=(
            "Read the home status: how many devices are inventoried and responding, plus "
            "the vacuum and climate state when present. Requires navig-home."
        ),
        accepted_intents=("status",),
        data_sources=("navig home status --json",),
        handler="navig_voice.skills.status:StatusSkill",
    )

    def handle(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        if ctx.home is None or not ctx.home.available():
            text = ctx.t("status_missing")
            return Reply(
                ok=False,
                speech=text,
                display_text=text,
                intent="status",
                skill=self.name,
                language=ctx.language_code,
                data={"blocked": "home_missing"},
            )
        result = ctx.home.status()
        payload = ctx.home.payload(result)
        if not result.ok or not isinstance(payload, dict):
            detail = failure_detail(result, "navig home status")
            text = ctx.t("status_failed", detail=detail)
            return Reply(
                ok=False,
                speech=text,
                display_text=text,
                intent="status",
                skill=self.name,
                language=ctx.language_code,
                data={"error": detail},
            )
        rows = [row for row in payload.get("devices") or [] if isinstance(row, dict)]
        if not rows:
            text = ctx.t("status_none")
            return Reply(
                speech=text,
                display_text=text,
                intent="status",
                skill=self.name,
                language=ctx.language_code,
                data={"devices": []},
            )
        reachable = sum(1 for row in rows if row.get("ok"))
        extra = self._extra(rows, payload, ctx)
        speech = ctx.t(
            "status_summary", devices=len(rows), reachable=reachable, extra=extra
        )
        lines = [
            f"{one_line(str(row.get('name') or row.get('device') or 'device'), 40)} "
            f"({row.get('kind') or 'other'}): {_state_line(row)}"
            for row in rows
        ]
        return Reply(
            speech=speech,
            display_text="\n".join(lines),
            intent="status",
            skill=self.name,
            language=ctx.language_code,
            data={
                "devices": rows,
                "reachable": reachable,
                "providers": payload.get("providers") or [],
            },
            directives=[{"type": "open", "target": "home"}],
            suggestions=(ctx.t("time_now", time="..."),),
        )

    def _extra(
        self, rows: list[dict[str, Any]], payload: dict[str, Any], ctx: SkillContext
    ) -> str:
        extra = ""
        vacuum = next((row for row in rows if row.get("kind") == "vacuum" and row.get("ok")), None)
        if vacuum is not None:
            attributes = _attributes(vacuum)
            state = attributes.get("status") or attributes.get("state") or vacuum.get("power")
            if isinstance(state, str) and state.strip():
                extra += ctx.t("status_extra_vacuum", state=state.strip())
        climate = next(
            (row for row in rows if row.get("kind") in ("climate", "humidifier") and row.get("ok")),
            None,
        )
        if climate is not None:
            attributes = _attributes(climate)
            target = attributes.get("target_temp")
            if target is None:
                target = attributes.get("humidity")
            if target is not None:
                extra += ctx.t("status_extra_climate", state=f"{target}")
        providers = [item for item in payload.get("providers") or [] if isinstance(item, dict)]
        if providers:
            ready = sum(1 for item in providers if item.get("ready"))
            extra += ctx.t(
                "status_extra_providers", ready=ready, total=len(providers)
            )
        return extra
