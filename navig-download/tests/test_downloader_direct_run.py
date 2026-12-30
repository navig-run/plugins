"""`downloader/main.py` keeps working when run as a script, not only as a module.

The file still carries an ``if __name__ == "__main__"`` entry, but its imports of
the plugin's own helpers were relative: run directly, ``__package__`` is empty and
the first header build raised ``ImportError: attempted relative import with no
known parent package``.
"""
from __future__ import annotations

import runpy
from pathlib import Path

import navig_download.downloader as _pkg

_MAIN = Path(_pkg.__file__).with_name("main.py")


def test_helpers_resolve_when_main_py_runs_as_a_plain_script():
    ns = runpy.run_path(str(_MAIN), run_name="direct_script")  # no parent package
    ua = ns["get_random_user_agent"]()
    assert isinstance(ua, str) and ua
