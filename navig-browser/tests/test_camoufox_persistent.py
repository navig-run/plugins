"""The Camoufox engine must reuse the controller's profile, like Playwright Firefox does.

Without ``persistent_context=True`` and ``user_data_dir`` Camoufox opens a fresh context every
run, so a TikTok login that stalls on 2FA/CAPTCHA loses its cookies and partial auth state.
These stub ``camoufox.async_api.AsyncCamoufox`` and read the kwargs, so no browser starts.
"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

from navig_browser import firefox as ff


class _FakeContext:
    pages: list = []

    async def new_page(self):  # noqa: D401
        return object()


def test_camoufox_launch_is_persistent_in_the_controller_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict = {}

    class FakeAsyncCamoufox:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def __aenter__(self):
            return _FakeContext()

        async def __aexit__(self, *exc):
            return None

    api = types.ModuleType("camoufox.async_api")
    api.AsyncCamoufox = FakeAsyncCamoufox
    pkg = types.ModuleType("camoufox")
    pkg.async_api = api
    monkeypatch.setitem(sys.modules, "camoufox", pkg)
    monkeypatch.setitem(sys.modules, "camoufox.async_api", api)
    monkeypatch.setattr(ff, "ensure_camoufox", lambda: True)

    profile = tmp_path / "tiktok-profile"
    ctl = ff.FirefoxController(engine="camoufox", user_data_dir=str(profile))
    asyncio.run(ctl._start_camoufox())

    assert seen.get("persistent_context") is True
    assert seen.get("user_data_dir") == str(profile)
    assert profile.is_dir()
    assert ctl.engine_name == "camoufox"
