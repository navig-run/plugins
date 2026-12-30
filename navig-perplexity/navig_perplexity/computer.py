"""The app's Computer surfaces: artifacts, skills and automations.

These are read-mostly capabilities that live outside the chat page. Reading them is safe and gives
an agent the catalogue; writing (installing a skill, creating an automation) is gated by the account
— automations in particular run as a Computer task and were refused live with *"You need more
credits to continue"* on a Pro account, so a failed write must be reported, never swallowed.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

ARTIFACTS = "/computer/artifacts"
SKILLS = "/computer/skills"
AUTOMATIONS = "/computer/automations"
CONNECTORS = "/computer/connectors"

CREDIT_HINTS = (
    "you need more credits",
    "add credits",
    "credits to continue",
    "out of credits",
    "upgrade to continue",
)


def credits_needed(text: str) -> bool:
    """Did the app refuse an action because the account has no Computer credits left?"""
    lowered = " ".join(str(text or "").lower().split())
    return any(hint in lowered for hint in CREDIT_HINTS)


@dataclass
class Artifact:
    name: str
    kind: str = ""
    meta: str = ""
    url: str = ""


@dataclass
class Skill:
    name: str
    author: str = ""
    summary: str = ""
    installed: bool = False
    category: str = ""


@dataclass
class Automation:
    title: str
    description: str = ""
    system_managed: bool = False


@dataclass
class Surface:
    route: str
    ok: bool
    items: list[Any] = field(default_factory=list)
    empty: bool = False
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "ok": self.ok,
            "count": len(self.items),
            "empty": self.empty,
            "note": self.note,
            "items": [asdict(item) if hasattr(item, "__dataclass_fields__") else item
                      for item in self.items],
        }


def artifact_from_text(text: str) -> Artifact:
    parts = [p.strip() for p in re.split(r"\n+", str(text or "")) if p.strip()]
    name = parts[0] if parts else "untitled artifact"
    return Artifact(name=name[:120], kind=(parts[1][:40] if len(parts) > 1 else ""),
                    meta=" · ".join(parts[2:4])[:120])


def skill_from_text(text: str) -> Skill:
    """A skill card reads ``Name / by author / Popular / description… / Install``."""
    lines = [ln.strip() for ln in re.split(r"\n+", str(text or "")) if ln.strip()]
    name = lines[0][:120] if lines else "unnamed skill"
    author = ""
    body: list[str] = []
    installed = False
    for line in lines[1:]:
        if line.lower() in {"install", "installed"}:
            installed = line.lower() == "installed"
            continue
        if line.lower().startswith("by "):
            author = line[3:].strip()[:60]
            continue
        if line.lower() in {"popular", "new"}:
            continue
        body.append(line)
    return Skill(name=name, author=author, summary=" ".join(body)[:240], installed=installed)


def automation_from_text(text: str) -> Automation:
    lines = [ln.strip() for ln in re.split(r"\n+", str(text or "")) if ln.strip()]
    title = lines[0][:120] if lines else "untitled automation"
    description = " ".join(lines[1:])[:240]
    return Automation(title=title, description=description)


def parse_install_failure(text: str) -> str:
    """The one-line reason a write was refused, for the CLI — never an empty success."""
    lowered = " ".join(str(text or "").split())
    if credits_needed(lowered):
        return (
            "the account has no Computer credits left — the app says "
            "\"You need more credits to continue\"; automations run as Computer tasks"
        )
    return lowered[:240] or "the app did not confirm the action"
