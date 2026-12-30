"""Shared test setup: every test runs in its own NAVIG config dir, with no credentials."""

from __future__ import annotations

# Pin the terminal width BEFORE anything imports Rich / Typer (the core suite's
# pattern, core/tests/conftest.py): both read it once, at import / console creation,
# and a narrow CI terminal cut option names out of --help and table cells
# ("--min-d…"), failing correct substring asserts. Assigned, not setdefault: a
# narrow COLUMNS inherited from the shell is the failure being removed.
import json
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

import pytest  # noqa: E402 — below the terminal pin on purpose

CREDENTIAL_ENV = (
    "HA_URL", "HA_TOKEN", "NAVIG_HA_URL", "NAVIG_HA_TOKEN",
    "GOVEE_API_KEY", "NAVIG_GOVEE_API_KEY",
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
    "NAVIG_TELEGRAM_BOT_TOKEN", "NAVIG_TELEGRAM_CHAT_ID",
    "HA_TTS_ENTITY", "NAVIG_HA_TTS_ENTITY",
    "HA_NOTIFY_SERVICE", "NAVIG_HA_NOTIFY_SERVICE",
    "NAVIG_NMAP_MAC_PREFIXES",
    "NAVIG_LG_PAT",
)


class _MemoryVault:
    """The three calls navig-home makes to the navig vault, kept in memory for one test."""

    kept: dict[str, str] = {}

    def get_secret(self, label):
        return self.kept[label]

    def put(self, label, payload, *, provider):
        assert provider == "home"
        self.kept[label] = json.loads(payload)["value"]

    def delete(self, label):
        return self.kept.pop(label, None) is not None


@pytest.fixture
def vault():
    """What this test keeps in the vault: ``{label: secret}``."""
    return _MemoryVault.kept


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """A private ``$NAVIG_CONFIG_DIR`` per test and no ambient credentials."""
    for name in CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    # The shared resolver reads the operator's real vault; a test must never see that token.
    from navig_home.providers import base  # noqa: PLC0415

    monkeypatch.setattr(base, "shared_telegram_token", lambda: "")
    # Nor any other secret in it: tests get an empty vault of their own.
    monkeypatch.setattr(base, "_vault", _MemoryVault)
    _MemoryVault.kept.clear()
    # Match a real terminal width so Rich tables are asserted, not truncated.
    monkeypatch.setenv("COLUMNS", "120")
    return tmp_path
