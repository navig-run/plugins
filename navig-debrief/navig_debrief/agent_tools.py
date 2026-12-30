"""Agent tool — let the NAVIG agent debrief the session it just worked through.

Read-only with respect to the user's files: it reads a transcript and writes a
report and/or a slide presentation under ``~/.navig/debrief/``. SAFE, so no
approval gate.

The navig import is guarded and only reachable from :func:`register_debrief_tools`,
which :mod:`navig_debrief.plugin` imports lazily — a standalone ``navig-debrief``
install never loads this module.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

try:
    from navig.tools.registry import BaseTool, ToolResult
except ImportError as exc:  # pragma: no cover — only navig loads this
    raise ImportError("navig_debrief.agent_tools needs navig (pip install navig)") from exc

from navig_debrief import service

_log = logging.getLogger(__name__)


class DebriefBuildTool(BaseTool):
    name = "debrief_build"
    description = (
        "Build a visual debrief of a DSH work session. Default: the HTML report "
        "(timeline, tool mix, files, commands) with optional PNG screenshots. With "
        "presentation=true it also builds the slide presentation (presentation.html) "
        "- the human-facing deck; presentation_spec renders an authored "
        "presentation.json instead of the automatic one. Deterministic facts from "
        "the transcript either way. Returns the merged manifest."
    )
    owner_only = False
    parameters = [
        {
            "name": "session",
            "type": "string",
            "required": False,
            "description": "Session id substring, 'last', or a .jsonl.zstd transcript path.",
        },
        {
            "name": "story",
            "type": "string",
            "required": False,
            "description": "Path to a story.json with curated sections (mermaid/markmap/mockups).",
        },
        {
            "name": "shots",
            "type": "boolean",
            "required": False,
            "description": "Also capture PNGs with headless Edge (default false).",
        },
        {
            "name": "presentation",
            "type": "boolean",
            "required": False,
            "description": "Also build the slide presentation (presentation.html) - default false.",
        },
        {
            "name": "presentation_spec",
            "type": "string",
            "required": False,
            "description": "presentation.json to render instead of the automatic deck.",
        },
        {
            "name": "profile",
            "type": "string",
            "required": False,
            "description": "Deck profile: standard | board (with presentation=true).",
        },
        {
            "name": "technical",
            "type": "boolean",
            "required": False,
            "description": "Append the developer evidence appendix to the deck.",
        },
    ]

    async def run(self, args: dict[str, Any], on_status=None) -> ToolResult:
        try:
            manifest = await asyncio.to_thread(
                service.build_report,
                session=args.get("session") or None,
                story=args.get("story") or None,
                shots=bool(args.get("shots", False)),
            )
            if args.get("presentation") or args.get("presentation_spec"):
                # Same output folder by default, so the deck's manifest merges the
                # report's keys — one result carries both artifacts.
                manifest = await asyncio.to_thread(
                    service.build_presentation,
                    session=args.get("session") or None,
                    story=args.get("story") or None,
                    presentation=args.get("presentation_spec") or None,
                    profile=str(args.get("profile") or "standard"),
                    technical=bool(args.get("technical", False)),
                )
            return ToolResult(self.name, True, output=manifest)
        except Exception as exc:  # noqa: BLE001 — tools must never raise
            return ToolResult(self.name, False, error=f"{type(exc).__name__}: {exc}")


def register_debrief_tools() -> None:
    """Register ``debrief_build`` on the agent registry (toolset ``debrief``)."""
    try:
        from navig.agent.agent_tool_registry import get_agent_tool_registry

        registry = get_agent_tool_registry()
    except Exception:  # noqa: BLE001 — agent subsystem absent (standalone CLI)
        return
    try:
        registry.register(DebriefBuildTool(), toolset="debrief")
    except Exception as exc:  # noqa: BLE001 — never block boot
        _log.warning("navig-debrief: agent tool registration skipped (%s)", exc)
