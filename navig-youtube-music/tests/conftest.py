"""Shared fixtures — hermetic by default, live only when explicitly enabled.

The plugin is installed editable into the runtime interpreter, but these tests must exercise
the *worktree* copy: the conftest prepends the plugin's package dir. NAVIG data is redirected
to a temp dir so state/events/exports never touch the operator's real files.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TESTS_ROOT = Path(__file__).resolve().parent
REPO_CORE = PLUGIN_ROOT.parents[1] / "core"
for path in (REPO_CORE, PLUGIN_ROOT, TESTS_ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("NAVIG_YOUTUBE_MUSIC_TOKEN", raising=False)
    yield tmp_path / "data"


@pytest.fixture
def fixture():
    def load(name: str):
        return json.loads((FIXTURES / name).read_text(encoding="utf-8"))

    return load


def running_local(**overrides):
    """A local_status() shape for an installed, running, API-enabled, paired app."""
    base = {
        "installed": True,
        "exe": {
            "path": r"C:\Apps\YouTube Music for Desktop\ytmdesktop.exe",
            "exists": True,
            "product": "YouTube Music for Desktop",
            "company": "Venipa",
            "version": "1.8.4-rc.0",
            "size": 123,
        },
        "user_data_dir": r"C:\Users\tester\AppData\Roaming\YouTube Music for Desktop",
        "running": True,
        "processes": [
            {
                "pid": 111,
                "name": "ytmdesktop.exe",
                "exe": r"C:\Apps\YouTube Music for Desktop\ytmdesktop.exe",
                "parent_pid": 1,
                "cdp_port": 9331,
                "main": True,
            }
        ],
        "main_pid": 111,
        "cdp": {
            "port": 9331,
            "listening": True,
            "app_verified": True,
            "devtools_active_port": 9331,
        },
        "api": {
            "path": r"C:\Users\tester\AppData\Roaming\YouTube Music for Desktop\app-settings.yml",
            "configured": True,
            "enabled": True,
            "port": 13091,
            "auth_required": True,
            "listening": True,
            "app_verified": True,
            "error": "",
        },
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return base


@pytest.fixture
def local(monkeypatch):
    """Patch the plugin's local identity probe; returns a setter."""

    def setter(**overrides):
        from navig_youtube_music import app as appmod

        status = running_local(**overrides)
        monkeypatch.setattr(appmod, "local_status", lambda: status)
        return status

    return setter
