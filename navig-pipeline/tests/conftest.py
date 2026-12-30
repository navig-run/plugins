"""Import THIS tree's packages first.

navig-pipeline, navig-audio, navig-generate, navig-media-core, navig-sdk and navig are installed from the MAIN
checkout (or PyPI), so in a worktree the tests would import those rather than the code under
test.
"""

from __future__ import annotations

# Pin the terminal width BEFORE anything imports Rich / Typer (the core suite's
# pattern, core/tests/conftest.py): both read it once, at import / console creation,
# and a narrow CI terminal cut option names out of --help and table cells
# ("--min-d…"), failing correct substring asserts. Assigned, not setdefault: a
# narrow COLUMNS inherited from the shell is the failure being removed.
import os as _os

_os.environ["COLUMNS"] = "200"
_os.environ["TERMINAL_WIDTH"] = "200"
# A CI runner (GITHUB_ACTIONS / FORCE_COLOR) makes Typer force a colour terminal: the
# option highlighter then styles "--" and "force" apart and "--force" is no longer a
# substring of the help. Typer's own switch for tests turns that off.
_os.environ["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"
# ...and Rich itself forces colour on FORCE_COLOR / PY_COLORS: plain text, like a pipe.
for _name in ("FORCE_COLOR", "PY_COLORS"):
    _os.environ.pop(_name, None)

import sys  # noqa: E402 — below the terminal pin on purpose
from pathlib import Path  # noqa: E402 — below the terminal pin on purpose

_PLUGIN = Path(__file__).resolve().parents[1]
_REPO = _PLUGIN.parents[1]

for _dep in (
    _REPO / "registry" / "sdk" / "python" / "navig_sdk",
    _REPO / "plugins" / "navig-generate" / "navig_generate",
    _REPO / "plugins" / "navig-media-core" / "navig_media_core",
    _REPO / "plugins" / "navig-audio" / "navig_audio",
    _REPO / "core" / "navig",
):
    if (_dep / "__init__.py").exists():
        sys.path.insert(0, str(_dep.parent))
sys.path.insert(0, str(_PLUGIN))
