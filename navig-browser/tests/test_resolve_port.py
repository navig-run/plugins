"""An explicit ``--port`` is an address; only an OMITTED ``--port`` follows the profile.

``_resolve_port`` read ``port == 9222`` as "the caller said nothing" and rewrote it to the
active profile's browser while that browser was up. That is the normal shape of a scripted
run: ``find_free_port()`` hands out 9222 first, and the pixel harness passes ``-p`` on every
call — so such a run drove (and screenshotted) whatever browser the operator happened to
have open, and only on runs where that browser happened to be running. Measured on this box:
active profile ``default`` on 9283, ``_resolve_port(None, 9222)`` returned 9283.

``None`` is now the only thing that means "unspecified". Bare invocations are unchanged —
no port + a live active profile → that profile, otherwise 9222 — while a literal 9222 is
honoured. The signatures are asserted too: they are what makes "left the default"
distinguishable from "asked for 9222", and the default is the only thing that can rot back.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from navig_browser import profiles, targets
from navig_browser.commands import cdp as cdp_cmd

_SRC = Path(cdp_cmd.__file__)

# A browser the operator has open, on a port nothing here ever binds.
PROFILE_PORT = 9283


class _Profile:
    def __init__(self, port: int) -> None:
        self.port = port


def _profile_is_up(monkeypatch, port: int = PROFILE_PORT) -> None:
    """Pretend an active profile exists and its browser is running."""
    monkeypatch.setattr(profiles, "resolve_active", lambda _name: _Profile(port))
    monkeypatch.setattr(targets, "probe_port", lambda *_a, **_k: object())


def test_explicit_9222_is_honoured_while_the_active_profile_is_up(monkeypatch):
    """THE regression: a pinned -p 9222 used to become the profile's port."""
    _profile_is_up(monkeypatch)
    assert cdp_cmd._resolve_port(None, 9222) == 9222


def test_every_explicit_port_is_honoured_while_the_profile_is_up(monkeypatch):
    _profile_is_up(monkeypatch)
    for port in (9222, 9223, 9283, 9999):
        assert cdp_cmd._resolve_port(None, port) == port, port


def test_an_omitted_port_still_follows_a_running_active_profile(monkeypatch):
    """The convenience it existed for — bare `navig cdp nav` matches `navig do`."""
    _profile_is_up(monkeypatch, PROFILE_PORT)
    assert cdp_cmd._resolve_port(None, None) == PROFILE_PORT


def test_an_omitted_port_falls_back_to_9222(monkeypatch):
    """No active profile → 9222; a profile that is down → 9222, not a dead port."""
    monkeypatch.setattr(profiles, "resolve_active", lambda _name: None)
    assert cdp_cmd._resolve_port(None, None) == 9222

    monkeypatch.setattr(profiles, "resolve_active", lambda _name: _Profile(PROFILE_PORT))
    monkeypatch.setattr(targets, "probe_port", lambda *_a, **_k: None)  # browser is DOWN
    assert cdp_cmd._resolve_port(None, None) == 9222


def test_an_explicit_port_short_circuits_the_profile_lookup(monkeypatch):
    """A pinned run must not pay a 0.3s probe (or touch the profile store) per call."""
    def boom(*_a, **_k):
        raise AssertionError("an explicit --port must not resolve a profile")

    monkeypatch.setattr(profiles, "resolve_active", boom)
    monkeypatch.setattr(targets, "probe_port", boom)
    assert cdp_cmd._resolve_port(None, 9222) == 9222


def _port_option_default(fn) -> object:
    default = inspect.signature(fn).parameters["port"].default
    return getattr(default, "default", default)  # typer OptionInfo, or a plain value


def _resolve_port_verbs() -> list[str]:
    """Every command that routes through `_resolve_port` — the surface that needs `None`."""
    tree = ast.parse(_SRC.read_text(encoding="utf-8"))
    return sorted(
        n.name for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef)
        and any(
            isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id == "_resolve_port"
            for c in ast.walk(n)
        )
    )


def test_the_verbs_that_resolve_take_port_as_optional():
    """Without `None` as the default, "left the default" and "typed 9222" are the same value."""
    verbs = _resolve_port_verbs()
    assert verbs, "no verb routes through _resolve_port — the scan found nothing"
    for name in verbs:
        assert _port_option_default(getattr(cdp_cmd, name)) is None, name


def test_eval_resolves_port_like_its_siblings():
    """It was the one action verb that never resolved, so it answered on 9222 alone."""
    assert "cdp_eval" in _resolve_port_verbs()
    assert cdp_cmd._resolve_port(None, 9222) == 9222


def test_launch_still_binds_a_literal_9222():
    """`cdp launch` creates a browser on a port — there is no existing port to redirect to."""
    assert _port_option_default(cdp_cmd.cdp_launch) == 9222
