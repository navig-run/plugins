"""Plugin entry point — three registrations, all best-effort.

1. **Module catalog** (``navig.plugins`` entry point): a free, toggleable
   ``domain_audit`` ModuleDef so the Store / desktop-OS surfaces can show the app.
2. **Agent tool**: ``domain_audit`` joins the agent registry so the model can run
   an audit and summarise it without shelling out.
3. **CLI** mounts independently (``navig.commands`` → ``navig domain-audit``).

Nothing here may break gateway boot: every import is lazy and every failure is a
warning, never an exception.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

_log = logging.getLogger(__name__)
_REGISTERED = False


# ── module catalog ───────────────────────────────────────────────────────────


def _module_def():
    import dataclasses

    from navig.modules.registry import ModuleDef, ModuleKind

    kwargs = dict(
        id="domain_audit",
        label="Domain Audit",
        description="Passive external audit of any domain: WHOIS/RDAP concealment, DNS "
        "posture, TLS metadata, email authentication, reputation and a reproducible "
        "0-100 scam-risk score — with the evidence stored next to it.",
        kind=ModuleKind.APP,
        category="operate",
        icon="globe",
        capability=None,
        surfaces=["cli:domain-audit"],
        requires=["gateway"],
        default_enabled=False,
        source="plugin",
    )
    supported = {field.name for field in dataclasses.fields(ModuleDef)}
    if "scope" in supported:
        kwargs["scope"] = "brain"
    if "app_category" in supported:
        kwargs["app_category"] = "Security"
    return ModuleDef(**kwargs)


# ── agent tool ───────────────────────────────────────────────────────────────


def _agent_tool_class():
    from navig.tools.registry import BaseTool, ToolResult

    class DomainAuditTool(BaseTool):
        """Run the passive audit and return a summary plus the stored report."""

        name = "domain_audit"
        description = (
            "Run a passive external security audit of a domain: WHOIS/RDAP concealment, "
            "DNSSEC/CAA, TLS certificate and protocol metadata, SPF/DMARC/DKIM/MTA-STS, "
            "blocklist standing, DNSFilter (tri-state, never guessed) and a reproducible "
            "0-100 scam-risk score. Use for 'is this domain legit', 'audit example.com', "
            "'why is this domain risky'. Returns the score, the top findings and the path "
            "to the stored JSON + Markdown report."
        )
        owner_only = False
        parameters = [
            {
                "name": "domain",
                "type": "string",
                "description": "Domain to audit, e.g. example.com",
                "required": True,
            },
            {
                "name": "sweep",
                "type": "boolean",
                "description": "Also resolve Certificate-Transparency subdomains (default true)",
                "required": False,
            },
            {
                "name": "timeout",
                "type": "integer",
                "description": "Per-request timeout in seconds (default 12)",
                "required": False,
            },
        ]

        async def run(self, args: dict[str, Any], on_status=None) -> Any:
            from navig_domain_audit.audit import run_audit

            begin = time.monotonic()
            domain = str(args.get("domain") or "").strip()
            if not domain:
                return ToolResult(
                    name=self.name,
                    success=False,
                    error="'domain' is required",
                    elapsed_ms=(time.monotonic() - begin) * 1000,
                )
            sweep = args.get("sweep")
            sweep = True if sweep is None else bool(sweep)
            try:
                timeout = float(args.get("timeout") or 12)
            except (TypeError, ValueError):
                timeout = 12.0
            try:
                report = await asyncio.to_thread(
                    run_audit, domain, sweep=sweep, timeout=timeout
                )
            except Exception as exc:  # noqa: BLE001
                return ToolResult(
                    name=self.name,
                    success=False,
                    error=f"domain_audit failed: {exc}",
                    elapsed_ms=(time.monotonic() - begin) * 1000,
                )

            scored = report.get("score") or {}
            findings = report.get("findings") or []
            lines = [
                f"{report.get('domain')}: scam-risk {scored.get('total')}/100 "
                f"({scored.get('band')})",
                f"findings: {sum(1 for f in findings if f['severity'] == 'P1')} P1, "
                f"{sum(1 for f in findings if f['severity'] == 'P2')} P2, "
                f"{sum(1 for f in findings if f['severity'] == 'P3')} P3",
            ]
            for finding in [f for f in findings if f["severity"] == "P1"][:5]:
                lines.append(f"P1 {finding['id']}: {finding['title']}")
            paths = report.get("paths") or {}
            if paths.get("markdown"):
                lines.append(f"report: {paths['markdown']}")
            return ToolResult(
                name=self.name,
                success=True,
                output="\n".join(lines),
                elapsed_ms=(time.monotonic() - begin) * 1000,
            )

    return DomainAuditTool


# ── registration ─────────────────────────────────────────────────────────────


def register() -> None:
    """Idempotent. Called by core's ``load_entry_point_plugins()`` at gateway boot."""
    global _REGISTERED
    if _REGISTERED:
        return

    try:
        from navig.modules.registry import register_module

        register_module(_module_def())
    except Exception as exc:  # pragma: no cover — never blocks boot
        _log.warning("navig-domain-audit: module registry unavailable (%s)", exc)

    try:
        from navig.agent.agent_tool_registry import get_agent_tool_registry

        get_agent_tool_registry().register(_agent_tool_class()(), toolset="security")
    except Exception as exc:  # pragma: no cover — agent may be disabled
        _log.warning("navig-domain-audit: agent tool unavailable (%s)", exc)

    _REGISTERED = True
