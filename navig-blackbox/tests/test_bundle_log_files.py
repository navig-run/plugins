"""The diagnostics bundle must ship the navig.log the logger is actually writing.

The structured logger opens ``get_config_manager().base_dir / "navig.log"``, and
``base_dir`` follows a project-local ``.navig``. The bundle used to read only the
GLOBAL config dir's navig.log, so a bundle made inside an app workspace omitted the
live application log.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import navig_blackbox._compat as compat
from navig_blackbox.bundle import _default_log_files


def _fake_navig_config(monkeypatch, base_dir: Path) -> None:
    mod = types.ModuleType("navig.config")
    mod.get_config_manager = lambda: types.SimpleNamespace(base_dir=base_dir)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "navig.config", mod)


def test_app_local_navig_log_is_included(monkeypatch, tmp_path):
    app_base = tmp_path / "app" / ".navig"
    global_cfg = tmp_path / "global"
    _fake_navig_config(monkeypatch, app_base)
    monkeypatch.setattr(compat, "config_dir", lambda: global_cfg)

    files = _default_log_files()

    assert app_base / "navig.log" in files
    assert global_cfg / "navig.log" in files
    assert files.index(app_base / "navig.log") < files.index(global_cfg / "navig.log")


def test_same_location_is_not_duplicated(monkeypatch, tmp_path):
    _fake_navig_config(monkeypatch, tmp_path)
    monkeypatch.setattr(compat, "config_dir", lambda: tmp_path)

    files = _default_log_files()

    assert files.count(tmp_path / "navig.log") == 1
