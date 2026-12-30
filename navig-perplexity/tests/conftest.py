"""Import THIS tree's packages first (same reason as navig-browser's conftest)."""

from __future__ import annotations

import sys
from pathlib import Path

_PLUGIN = Path(__file__).resolve().parents[1]
_REPO = _PLUGIN.parents[1]

for _dep in (
    _REPO / "registry" / "sdk" / "python" / "navig_sdk",
    _REPO / "core" / "navig",
):
    if (_dep / "__init__.py").exists():
        sys.path.insert(0, str(_dep.parent))
sys.path.insert(0, str(_PLUGIN))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_feed(tmp_path, monkeypatch):
    """`brief --telegram` records in NAVIG's Feed; never the operator's, here or on their Brain."""
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_BRAIN_LINK_FILE", str(tmp_path / "no-brain-link.json"))


@pytest.fixture(autouse=True)
def _no_real_telegram_token(monkeypatch):
    """The shared resolver reads the operator's real vault; a test must never see that token."""
    from navig_perplexity import telegram  # noqa: PLC0415

    monkeypatch.setattr(telegram, "_shared_token", lambda: "")


@pytest.fixture(autouse=True)
def _nothing_real_is_reached(monkeypatch):
    """No test may open the operator's Perplexity, search the web or spend an AI call."""
    from navig_perplexity import app_launch, brief, providers  # noqa: PLC0415

    def _off(topic, *, research=False, note=""):
        raise providers.ProviderError("off in tests")

    monkeypatch.setenv("NAVIG_PERPLEXITY_AUTOSTART", "0")
    monkeypatch.setattr(app_launch, "store_exe", lambda: None)
    monkeypatch.setattr(providers, "ask_google", _off)
    monkeypatch.setattr(providers, "ask_web", _off)
    # The operator's own language setting must not decide what a test reads.
    monkeypatch.setattr(brief, "operator_language", lambda: None)
