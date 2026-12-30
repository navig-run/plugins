"""Companion skills — markdown manifests that describe spoken intents.

A skill is a ``SKILL.md`` with YAML frontmatter (the same format the NAVIG agent
already loads from ``navig.skills``) plus a handler in this package. Keeping the
manifest declarative means the agent, the CLI and (later) Echo's voice router all
see the same intent list, with the same safety label.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SKILLS_DIR = Path(__file__).resolve().parent / "skills"


@dataclass(frozen=True)
class CompanionSkill:
    id: str
    name: str
    description: str
    command: str
    safety: str
    tags: tuple[str, ...]
    path: Path


def _frontmatter(text: str) -> dict[str, Any]:
    if not text.startswith("---"):
        return {}
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}
    try:
        import yaml

        data = yaml.safe_load(parts[1])
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - a bad manifest is skipped, not fatal
        return {}


def load_skills() -> list[CompanionSkill]:
    skills: list[CompanionSkill] = []
    if not SKILLS_DIR.is_dir():
        return skills
    for manifest in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        try:
            meta = _frontmatter(manifest.read_text(encoding="utf-8"))
        except OSError:
            continue
        skill_id = str(meta.get("id") or manifest.parent.name)
        name = str(meta.get("name") or skill_id)
        description = str(meta.get("description") or "").strip()
        command = str(meta.get("command") or f"navig companion {skill_id}")
        safety = str(meta.get("safety") or "safe")
        tags_raw = meta.get("tags") or ()
        tags = tuple(str(tag) for tag in tags_raw) if isinstance(tags_raw, (list, tuple)) else ()
        skills.append(
            CompanionSkill(
                id=skill_id,
                name=name,
                description=description,
                command=command,
                safety=safety,
                tags=tags,
                path=manifest,
            )
        )
    return skills


def find(skill_id: str) -> CompanionSkill | None:
    for skill in load_skills():
        if skill.id == skill_id:
            return skill
    return None

