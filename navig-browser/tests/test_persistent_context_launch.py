"""A persistent profile is launched with the argument Playwright actually has.

`BrowserController.start` passed `user_data_path=` to `launch_persistent_context`,
whose parameter is `user_data_dir`. Nothing set `BrowserConfig.user_data_dir` for
years, so the TypeError surfaced only when a standing goal first asked for a profile.
"""

from __future__ import annotations

import ast
import inspect

from navig_browser import controller


def test_the_persistent_launch_names_playwrights_own_parameter():
    tree = ast.parse(inspect.getsource(controller))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "launch_persistent_context"
    ]
    assert calls, "the persistent launch is gone — this guard needs a new subject"
    for call in calls:
        names = {kw.arg for kw in call.keywords if kw.arg}
        assert "user_data_dir" in names and "user_data_path" not in names
