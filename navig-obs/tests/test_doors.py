"""Doors: QR matrices, presets, the operator's own doors, and the two commands."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from navig_obs.commands import show as show_cmd
from navig_obs.commands.obs import obs_app
from navig_obs.show import doors

runner = CliRunner()


def test_qr_rows_are_a_square_bit_matrix():
    rows = doors.qr_rows("https://schema.cx/missions")
    assert len(rows) == len(rows[0]) >= 21
    assert set("".join(rows)) <= {"0", "1"}
    assert rows[0].startswith("1111111")  # the finder pattern, top-left


def test_builtin_doors_are_schema_pages_and_custom_ones_load(tmp_path):
    # No profile configured: the built-in compatibility profile's doors.
    for d in doors.profile_doors().values():
        assert d["url"].startswith("https://schema.cx")
    f = tmp_path / "doors.json"
    f.write_text(json.dumps({"Support": {"url": "https://example.org/give", "label": "SCAN // FUND"},
                             "bad": {"url": "javascript:alert(1)"}}), encoding="utf-8")
    all_ = doors.all_doors(f)
    assert all_["support"]["label"] == "SCAN // FUND"
    assert "bad" not in all_  # only http(s) doors


def test_resolve_a_url_and_refuse_nonsense(tmp_path):
    d = doors.resolve("https://schema.cx/z/kazan/", tmp_path / "none.json")
    assert d["code"] == "SCHEMA.CX/Z/KAZAN"
    try:
        doors.resolve("nowhere", tmp_path / "none.json")
    except KeyError:
        pass
    else:
        raise AssertionError("an unknown door must not resolve")


class Rec:
    def __init__(self):
        self.calls = []

    def request(self, rtype, data=None):
        self.calls.append((rtype, data))
        return {}


def _capture(monkeypatch):
    rec = Rec()
    monkeypatch.setattr(show_cmd, "_with_obs", lambda move: move(rec))
    return rec


def test_qr_command_sends_the_matrix(monkeypatch):
    rec = _capture(monkeypatch)
    res = runner.invoke(obs_app, ["show", "qr", "missions", "--seconds", "30"])
    assert res.exit_code == 0, res.output
    data = rec.calls[-1][1]["requestData"]
    assert data["event_name"] == "schema-qr"
    assert data["event_data"]["text"] == "schema.cx/missions"
    assert data["event_data"]["ms"] == 30000 and data["event_data"]["rows"]
    res = runner.invoke(obs_app, ["show", "qr", "off"])
    assert rec.calls[-1][1]["requestData"]["event_data"] == {"rows": []}


def test_bubble_command_carries_text_and_code(monkeypatch):
    rec = _capture(monkeypatch)
    res = runner.invoke(obs_app, ["show", "bubble", "The Council demands passports.", "--code", "missions"])
    assert res.exit_code == 0, res.output
    ev = rec.calls[-1][1]["requestData"]["event_data"]
    assert ev["bubble"] == "The Council demands passports."
    assert ev["code"] == "SCHEMA.CX/MISSIONS"


def test_unknown_door_is_a_usage_error(monkeypatch):
    _capture(monkeypatch)
    res = runner.invoke(obs_app, ["show", "qr", "nowhere"])
    assert res.exit_code == 2


def test_fx_plays_an_installed_clip_and_refuses_an_unknown_one(tmp_path, monkeypatch):
    (tmp_path / "rgb-flare.webm").write_bytes(b"x")
    monkeypatch.setattr(show_cmd, "fx_dir", lambda: tmp_path)
    rec = _capture(monkeypatch)
    res = runner.invoke(obs_app, ["show", "fx", "rgb-flare"])
    assert res.exit_code == 0, res.output
    (_, settings), (_, action) = rec.calls[-2:]
    assert settings["inputName"] == "SCHEMA · FX"
    assert settings["inputSettings"]["local_file"].endswith("rgb-flare.webm")
    assert action["mediaAction"].endswith("RESTART")
    assert runner.invoke(obs_app, ["show", "fx", "nope"]).exit_code == 2
