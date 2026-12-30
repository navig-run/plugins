"""Companion skills and context rendering."""

from __future__ import annotations

from navig_companion import context as ctx
from navig_companion import skills as skills_mod


def test_skills_load_with_manifest():
    skills = skills_mod.load_skills()
    ids = {skill.id for skill in skills}
    assert {"quiz", "brief", "thoughts", "music"} <= ids
    quiz = skills_mod.find("quiz")
    assert quiz is not None
    assert quiz.safety == "safe"
    assert quiz.command.startswith("navig companion")
    assert "A–D" in quiz.description or "A-D" in quiz.description


def test_context_prompt_names_absence_honestly():
    prompt = ctx.context_prompt(
        {
            "now": "2026-10-21T09:00",
            "notifications": [],
            "spaces": [],
        }
    )
    assert "Unread notifications: none" in prompt
    assert "Now:" in prompt


def test_context_prompt_renders_feed_and_spaces():
    prompt = ctx.context_prompt(
        {
            "now": "2026-10-21T09:00",
            "notifications": [
                {
                    "title": "Build finished",
                    "body": "CI is green",
                    "type": "ci",
                    "priority": "high",
                }
            ],
            "spaces": ["`echo` — 80%"],
        }
    )
    assert "Build finished" in prompt
    assert "CI is green" in prompt
    assert "active spaces" in prompt.lower()
