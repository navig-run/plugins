"""One plugin, one paperwork space.

The space that holds the company's paperwork was renamed `company-paperwork` → `company`
on 2026-10-22, and the plugin kept the old literal in two places: the `paperwork reply`
default and the benefits/housing entries of `HANDOFF_MAP`. Any invocation without
`--space`, and any filing of a CAF or landlord letter, then failed with
`✗ space not found: 'company-paperwork'` — which is exactly how two scheduled jobs
started failing with exit code 2 on 2026-10-26.

These two assertions pin the invariant: the defaults and the routing table name the same
space, and it is the one that exists. A rename must change this constant in one place.
"""

from __future__ import annotations

import inspect

from navig_cabinet.paperwork import signals
from navig_cabinet.paperwork.commands import paperwork as PW

SPACE = "company"


def _space_defaults() -> dict[str, object]:
    """Every `paperwork` command that takes a `--space` option, with its default."""
    found: dict[str, object] = {}
    for name, obj in vars(PW).items():
        if not name.startswith("cmd_") or not callable(obj):
            continue
        param = inspect.signature(obj).parameters.get("space")
        if param is not None and param.default is not inspect.Parameter.empty:
            found[name] = param.default
    return found


def test_every_command_defaults_to_the_paperwork_space():
    defaults = _space_defaults()
    assert defaults, "no --space option found on the paperwork commands"
    assert set(defaults.values()) == {SPACE}, defaults


def test_handoff_map_files_into_that_same_space():
    routed = {
        key: value["space"]
        for key, value in signals.HANDOFF_MAP.items()
        if value["space"]
    }
    assert set(routed.values()) == {SPACE}, routed
    # The dossiers a space works with stay in the space tree, not the encrypted cabinet.
    assert routed["benefits"] == SPACE
    assert routed["housing"] == SPACE
