"""`navig obs show character`: a cast member's cue, and fields the page itself knows.

`--character NAME` sends to that member's own page event; `--set key=value`
adds fields (a costume, a gadget) without navig having to know what they mean.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_obs.commands import show as show_cmd
from navig_obs.commands.obs import obs_app
from navig_obs.show import profile as profile_mod

runner = CliRunner()


class Rec:
    def __init__(self):
        self.calls = []

    def request(self, rtype, data=None):
        self.calls.append((rtype, data))
        return {}


@pytest.fixture
def show(tmp_path, monkeypatch):
    path = tmp_path / "show.json"
    path.write_text(
        json.dumps(
            {
                "profileVersion": 1,
                "events": {"character": "host"},
                "cast": {"anchor": {"event": "anchor"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(profile_mod.ENV, str(path))
    monkeypatch.setattr("navig_obs.show.settings._cfg_one", lambda _k: None)
    profile_mod.reset_cache()
    rec = Rec()
    monkeypatch.setattr(show_cmd, "_with_obs", lambda move: move(rec))
    return rec


def _last(rec):
    data = rec.calls[-1][1]["requestData"]
    return data["event_name"], data["event_data"]


def test_set_sends_a_field_to_the_host(show):
    r = runner.invoke(obs_app, ["show", "character", "--set", "gear=monocle"])
    assert r.exit_code == 0, r.output
    assert _last(show) == ("host", {"gear": "monocle"})


def test_null_takes_it_off(show):
    runner.invoke(obs_app, ["show", "character", "--set", "gear=null"])
    assert _last(show) == ("host", {"gear": None})


def test_a_cast_member_gets_its_own_event(show):
    r = runner.invoke(
        obs_app,
        ["show", "character", "--character", "anchor", "--set", "costume=night"],
    )
    assert r.exit_code == 0, r.output
    assert _last(show) == ("anchor", {"costume": "night"})
    runner.invoke(obs_app, ["show", "character", "panic", "--character", "anchor"])
    assert _last(show) == ("anchor", {"act": "panic"})


def test_an_unknown_member_or_a_bad_set_is_refused(show):
    r = runner.invoke(obs_app, ["show", "character", "panic", "--character", "ghost"])
    assert r.exit_code == 2 and "anchor" in r.output
    r = runner.invoke(obs_app, ["show", "character", "--set", "no-equals"])
    assert r.exit_code == 2
    r = runner.invoke(obs_app, ["show", "character", "--set", "Bad Key=x"])
    assert r.exit_code == 2
