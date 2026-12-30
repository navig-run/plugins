"""The ``automations`` config subtree — project registry, review time and safety knobs.

Everything is read through core's :class:`ConfigManager` with a defensive
fallback: a missing or unreadable config must never stop a task from being
listed, only make the feature it configures report its default honestly.

Shape::

    automations:
      default_project: NAVIG
      projects:
        NAVIG:
          title: NAVIG
          space: ~/NAVIG            # optional briefs root
        SCHEMA:
          title: Schema
      review:
        enabled: true
        time: "08:30"
        limit: 12
      shell:
        dry_run: true
        allowlist: ["navig host test"]
      digest:
        router_alias: navig/smart
      agent:
        default: orchestrator
      campaigns:
        auto_run: false          # opt-in: the headless worker runs nothing until true
        agent: orchestrator      # agent id the campaign worker spawns
        timeout: 300             # seconds per agent run
        lease_seconds: 900       # how long one claim holds the campaign
        retry_after_seconds: 3600  # do not re-attempt the same task inside this window
        prompt: ""               # template; empty = DEFAULT_CAMPAIGN_PROMPT
"""

from __future__ import annotations

import re
from typing import Any

_SLUG = re.compile(r"[^a-z0-9]+")
_TIME = re.compile(r"^(\d{1,2}):(\d{2})$")

#: What the headless campaign worker tells the agent, unless the operator overrides
#: ``automations.campaigns.prompt``. Placeholders are the same ones an action
#: template can use (``{task_title}``, ``{campaign_phase}``, …).
DEFAULT_CAMPAIGN_PROMPT = (
    "Campaign {campaign_title} · phase {campaign_phase}\n"
    "Goal: {campaign_goal}\n"
    "Next task: {task_title}\n"
    "{task_notes}\n"
    "Do this one task in this pass, then stop. Write the proof (a file, the "
    "command output, the commit) into the campaign workspace at "
    "{campaign_workspace} so the checkpoint can cite it."
)


def slugify(value: str) -> str:
    """A stable, URL- and callback-safe project id."""
    cleaned = _SLUG.sub("-", str(value or "").strip().lower()).strip("-")
    return cleaned[:48] or "project"


def _bool(value: Any, default: bool) -> bool:
    try:
        from navig.core.coerce import coerce_bool

        return coerce_bool(value, default=default)
    except Exception:  # noqa: BLE001 — standalone/partial install
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return default


def _automations(config: dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(config, dict):
        # An explicit mapping is authoritative, even when empty: callers use {}
        # to mean "no automations config" and must not fall through to the
        # operator's real config.yaml.
        if "automations" in config:
            node = config.get("automations")
            return dict(node) if isinstance(node, dict) else {}
        return dict(config)
    try:
        from navig.config import get_config_manager

        cm = get_config_manager()
        reader = getattr(cm, "get_live", None) or getattr(cm, "get", None)
        node = reader("automations", {}) if reader is not None else {}
        return dict(node) if isinstance(node, dict) else {}
    except Exception:  # noqa: BLE001 — CLI must still work before NAVIG is set up
        return {}


def projects(config: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """``{project_id: {title, space?, ...}}`` from ``automations.projects``."""
    raw = _automations(config).get("projects") or {}
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        entry = dict(value) if isinstance(value, dict) else {"title": str(value or key)}
        entry.setdefault("title", str(key))
        out[slugify(str(key))] = entry
    return out


def project_title(project_id: str, config: dict[str, Any] | None = None) -> str:
    entry = projects(config).get(slugify(project_id)) or {}
    return str(entry.get("title") or project_id)


def default_project(config: dict[str, Any] | None = None) -> str | None:
    node = _automations(config)
    explicit = str(node.get("default_project") or "").strip()
    if explicit:
        return slugify(explicit)
    known = projects(config)
    return next(iter(known), None)


def review(config: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = _automations(config).get("review") or {}
    node = dict(raw) if isinstance(raw, dict) else {}
    return {
        "enabled": _bool(node.get("enabled", True), True),
        "time": normalize_time(node.get("time") or "08:30"),
        "limit": _int(node.get("limit"), 12, low=1, high=20),
        "chat": str(node.get("chat") or "").strip() or None,
    }


def normalize_time(value: Any) -> str:
    """``8:5`` / ``8:05`` / ``08:05`` → ``08:05``; anything else → ``08:30``."""
    match = _TIME.match(str(value or "").strip())
    if not match:
        return "08:30"
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return "08:30"
    return f"{hour:02d}:{minute:02d}"


def cron_expression(time_text: str | None = None) -> str:
    """``08:30`` → ``30 8 * * *`` — a daily Vixie cron expression."""
    hour, minute = normalize_time(time_text or review()["time"]).split(":")
    return f"{int(minute)} {int(hour)} * * *"


def shell(config: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = _automations(config).get("shell") or {}
    node = dict(raw) if isinstance(raw, dict) else {}
    allow = node.get("allowlist") or []
    if isinstance(allow, str):
        allow = [allow]
    return {
        "dry_run": _bool(node.get("dry_run", True), True),
        "allowlist": [str(item).strip() for item in allow if str(item).strip()],
    }


def router_alias(config: dict[str, Any] | None = None) -> str:
    raw = _automations(config).get("digest") or {}
    node = dict(raw) if isinstance(raw, dict) else {}
    return str(node.get("router_alias") or "navig/smart").strip() or "navig/smart"


def agent_default(config: dict[str, Any] | None = None) -> str:
    raw = _automations(config).get("agent") or {}
    node = dict(raw) if isinstance(raw, dict) else {}
    return str(node.get("default") or "orchestrator").strip() or "orchestrator"


def campaigns(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """The headless campaign worker's knobs — **off by default**.

    ``auto_run`` is the explicit opt-in: with it false (the default) the worker
    claims nothing and spawns nothing, whatever the CLI asks for. ``timeout`` is
    one agent run, ``lease_seconds`` is how long one claim holds the campaign,
    and ``retry_after_seconds`` is how long a task that was just attempted is
    skipped so one campaign does not spend its whole budget on the same task.
    """
    raw = _automations(config).get("campaigns") or {}
    node = dict(raw) if isinstance(raw, dict) else {}
    prompt = str(node.get("prompt") or "").strip()
    return {
        "auto_run": _bool(node.get("auto_run", False), False),
        "agent": str(node.get("agent") or "").strip() or agent_default(config),
        "timeout": _int(node.get("timeout"), 300, low=30, high=3600),
        "lease_seconds": _int(node.get("lease_seconds"), 900, low=60, high=86400),
        "retry_after_seconds": _int(
            node.get("retry_after_seconds"), 3600, low=60, high=604800
        ),
        "prompt": prompt or DEFAULT_CAMPAIGN_PROMPT,
    }


def _int(value: Any, default: int, *, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


__all__ = [
    "DEFAULT_CAMPAIGN_PROMPT",
    "agent_default",
    "campaigns",
    "cron_expression",
    "default_project",
    "normalize_time",
    "project_title",
    "projects",
    "review",
    "router_alias",
    "shell",
    "slugify",
]
