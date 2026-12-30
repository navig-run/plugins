"""The phrases the chat surface and the skill promise to understand.

The parser is the contract: a phrase it claims must act, and a phrase it declines must
fall through to the agent instead of guessing. Both directions are pinned here.
"""

from __future__ import annotations

import pytest

from navig_display import nl


@pytest.mark.parametrize(
    ("text", "action", "level", "delta", "selectors"),
    [
        ("dim the screens", "step", None, -20, ()),
        ("dim", "step", None, -20, ()),
        ("make the displays darker", "step", None, -20, ()),
        ("a bit dimmer please", "step", None, -10, ()),
        ("much darker", "step", None, -30, ()),
        ("screen too bright", "step", None, -20, ()),
        ("turn the brightness down", "step", None, -20, ()),
        ("brighter", "step", None, 20, ()),
        ("increase the brightness", "step", None, 20, ()),
        ("brighten the benq", "step", None, 20, ("benq",)),
        ("dim the screens to 20", "set", 20, None, ()),
        ("dim 20", "set", 20, None, ()),
        ("dim 20 percent", "set", 20, None, ()),
        ("brightness to 30", "set", 30, None, ()),
        ("brightness 55", "set", 55, None, ()),
        ("set brightness 40", "set", 40, None, ()),
        ("set benq 40", "set", 40, None, ("benq",)),
        ("set monitor 3 45", "set", 45, None, ("3",)),
        ("dim the dell screens to 15", "set", 15, None, ("dell",)),
        ("dim left screen by 10", "step", None, -10, ("left",)),
        ("dim monitor 2", "step", None, -20, ("2",)),
        ("restore brightness", "restore", None, None, ()),
        ("reset the screens", "restore", None, None, ()),
        ("what is my brightness", "status", None, None, ()),
        ("how bright are my screens", "status", None, None, ()),
        ("show displays", "status", None, None, ()),
        ("what are my monitors", "status", None, None, ()),
    ],
)
def test_parse_owns_the_phrase(text, action, level, delta, selectors):
    intent = nl.parse(text)
    assert intent is not None, text
    assert intent.action == action
    assert intent.level == level
    assert intent.delta == delta
    assert intent.selectors == selectors


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "/display list",
        "tell me a joke",
        "the sun is bright",
        "what is the brightness of the sun",
        "make it 40",
        "30%",
        "email my boss",
    ],
)
def test_parse_declines_anything_else(text):
    assert nl.parse(text) is None


def test_a_restore_of_something_else_is_left_to_the_caller_to_resolve():
    # Like "dim the lights": the verb is ours, the target is not — the chat handler
    # resolves selectors against real monitors and falls through when it does not match.
    intent = nl.parse("restore the database")
    assert intent is not None and intent.selectors == ("database",)


def test_unknown_target_stays_a_selector_for_the_caller_to_resolve():
    # "dim the lights" must parse as OUR verb plus a target, so the chat handler can
    # resolve it against real monitors and fall through when it is not a monitor.
    intent = nl.parse("dim the lights")
    assert intent is not None and intent.selectors == ("lights",)


def test_slash_commands_are_never_natural_language():
    assert nl.parse("/dim") is None
