"""The show profile: a show described as data, the generic defaults, and the
compatibility profile an install with no profile keeps running on."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_obs.commands.obs import obs_app
from navig_obs.show import _legacy, events, moments, voices
from navig_obs.show import profile as profile_mod
from navig_obs.show.settings import load_settings

PROFILE_FIXTURE = Path(__file__).parent / "fixtures" / "show-profile.json"

runner = CliRunner()


@pytest.fixture
def desk(monkeypatch):
    """The neutral fixture show ("Night Desk") is the configured profile."""
    monkeypatch.setenv(profile_mod.ENV, str(PROFILE_FIXTURE))
    monkeypatch.setattr("navig_obs.show.settings._cfg_one", lambda _k: None)
    profile_mod.reset_cache()
    return profile_mod.active()


def _doc(**over):
    return {"profileVersion": 1, **over}


# ── which profile is active ──────────────────────────────────────────────────
def test_no_profile_is_the_compatibility_profile():
    p = profile_mod.active()
    assert p.legacy and p.source == _legacy.SOURCE
    assert p.event("toast") == _legacy.PROFILE["events"]["toast"]


def test_the_compatibility_profile_honours_its_own_contract():
    # It is parsed by the same validator every production's file goes through.
    _norm, warnings = profile_mod.validate(_legacy.PROFILE)
    assert warnings == []


def test_a_configured_profile_wins_and_leaks_nothing_of_the_compatibility_one(desk):
    assert not desk.legacy and desk.name == "Night Desk"
    s = load_settings()
    assert (s.toast_event, s.character_event, s.feed_event, s.cue_input) == (
        "desk-toast", "host", "hostFeed", "Desk · Cue")
    assert s.deploy_feed == "https://deploys.test/patches"
    assert s.events_feed == "https://events.test/events"
    assert s.brb_scene == "Desk BRB"
    merged = json.dumps(desk.raw, ensure_ascii=False).lower()
    for word in ("schema", "pigeon", "civic", "grid"):
        assert word not in merged, word


def test_a_minimal_profile_runs_on_neutral_defaults(tmp_path, monkeypatch):
    f = tmp_path / "bare.json"
    f.write_text(json.dumps(_doc(name="Bare")), encoding="utf-8")
    monkeypatch.setenv(profile_mod.ENV, str(f))
    monkeypatch.setattr("navig_obs.show.settings._cfg_one", lambda _k: None)
    p = profile_mod.active()
    assert p.event("toast") == "show-toast" and p.cue_input == "Show · Cue"
    s = load_settings()
    assert s.deploy_feed == "" and s.events_feed == "" and s.brb_scene == ""
    assert voices.defaults() == voices.SAFETY  # no voice of anyone else's
    assert events.line({"kind": "anything"}) is None
    assert voices.deploy_line(["a"], "en", "headline") is None


def test_an_unreadable_profile_runs_on_generic_defaults_never_another_show(tmp_path, monkeypatch, caplog):
    f = tmp_path / "broken.json"
    f.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv(profile_mod.ENV, str(f))
    p = profile_mod.active()
    assert not p.legacy and p.warnings and p.event("toast") == "show-toast"
    assert "unusable" in caplog.text


def test_an_edited_profile_is_read_again(tmp_path, monkeypatch):
    f = tmp_path / "p.json"
    f.write_text(json.dumps(_doc(name="One")), encoding="utf-8")
    monkeypatch.setenv(profile_mod.ENV, str(f))
    assert profile_mod.active().name == "One"
    import os

    f.write_text(json.dumps(_doc(name="Two")), encoding="utf-8")
    st = f.stat()
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert profile_mod.active().name == "Two"


# ── validation ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("doc", "msg"),
    [
        ({}, "profileVersion"),
        (_doc(events={"toast": "bad name!"}), "events.toast"),
        (_doc(feeds={"deploys": "http://example.test/x"}), "feeds.deploys"),
        (_doc(character={"kicker": {"english": "X"}}), "two-letter"),
        (_doc(captions={"fixes": [{"pattern": "(", "replace": "x"}]}), "does not compile"),
        (_doc(actions={"go": {"base": "https://x.test", "path": "nope"}}), "path starting with /"),
        (_doc(actions={"go": {"base": "https://x.test", "path": "/x", "method": "TRACE"}}), "method"),
        (_doc(air={"leasePath": "lease"}), "air.leasePath"),
        (_doc(studio={"layers": {"floor": {}}}), "layers are"),
        (_doc(doors={"x": {"url": "javascript:alert(1)"}}), "doors.x.url"),
        (_doc(deploy={"maxLayers": 0}), "maxLayers"),
        (_doc(character={"clipSeconds": {"x": 600}}), "clipSeconds"),
    ],
)
def test_a_broken_contract_is_refused_with_where(doc, msg):
    with pytest.raises(profile_mod.ProfileError, match=msg):
        profile_mod.parse(doc)


def test_unknown_keys_are_warnings_not_refusals():
    p = profile_mod.parse(_doc(future={"x": 1}, events={"later": "x"}))
    assert any("future" in w for w in p.warnings) and any("events.later" in w for w in p.warnings)


# ── the profile drives the show ──────────────────────────────────────────────
def test_event_lines_come_from_the_profile(desk):
    ev = {"kind": "guest_arrived", "venue": {"name": "Blue Room"}, "payload": {"guestName": "Ada"}}
    assert events.line(ev) == "Ada arrived in BLUE ROOM."
    assert events.line({"kind": "guest_arrived", "venue": {"slug": "blue"}}, "fr") == "Un invité est arrivé à BLUE."
    assert events.line({"kind": "venue_opened"}) is None  # needs a place
    assert events.line({"kind": "show_live"}, "de") == "The show is live."  # English fallback
    assert events.tone({"kind": "guest_arrived"}) == "guest"
    assert events.tone({"kind": "other"}) == "info"


def test_the_deploy_line_comes_from_the_profile(desk):
    assert voices.deploy_line(["lobby"], "en", "New chairs.") == "Night Desk updated. New chairs."
    assert voices.deploy_line(["lobby", "bar", "stage"], "fr", "New chairs.") == (
        "Night Desk a touché le hall et le bar, et 1 autre.")
    assert voices.deploy_line(["lobby", "bar"], "en") == "Night Desk touched the lobby and the bar."
    assert voices.deploy_line(["unknown"], "en") is None
    assert voices.kicker("fr") == "BUREAU DE NUIT" and voices.kicker("de") == "NIGHT DESK"


def test_voices_take_the_profile_style_note(desk):
    d = voices.defaults()
    assert (d["en"].provider, d["en"].voice) == ("mimo", "Dean")
    assert d["en"].style == "A calm late-night host, a little wry."
    assert d["fr"] == voices.SAFETY["fr"]


def test_moments_are_named_after_the_character(desk, tmp_path):
    assert moments.label_prefix() == "host-" and moments.side_lines() == "host.jsonl"
    m = moments.validate({"token": "t" * 20, "kind": "encore"}, "t" * 20)
    assert m["kind"] == "encore"
    with pytest.raises(moments.MomentRejected):
        moments.validate({"token": "t" * 20, "kind": "hacker"}, "t" * 20)  # not this show's
    from navig_obs.show import clips

    assert clips.post_seconds() == {**profile_mod.GENERIC_CLIP_SECONDS, "encore": 11.0}


def test_scenes_studio_camera_and_doors_come_from_the_profile(desk):
    from navig_obs.commands import camera, studio_layers
    from navig_obs.show import actions, doors, frames, opening, outro

    assert frames.Director().brb_scene == "Desk BRB" and frames.never_leave() == ("Desk Panic",)
    o = opening.OpeningSettings()
    assert (o.signal_lost_scene, o.title_scene, o.fallback_scene) == ("Desk Static", "Desk Title", "Desk Main")
    assert opening.fx_event() == "desk-fx" and outro.OutroSettings().scene == "Desk Goodnight"
    assert studio_layers.in_layer("map", "Desk · Map") and studio_layers.in_layer("cast", "Host")
    assert studio_layers.in_layer("cast", "Desk · FX") and studio_layers.in_layer("audio", "Desk · Cue")
    assert studio_layers.in_layer("bg", "Desk · Texture · Rain") and studio_layers.in_layer("hud", "Desk · Music")
    assert camera.filter_names() == ("Desk grade", "Desk sharpen")
    assert actions.fx_input() == "Desk · FX" and actions.fx_dir().parts[-2:] == ("night-desk", "fx")
    assert doors.qr_event() == "desk-qr" and list(doors.all_doors(Path("/nonexistent"))) == ["home"]


def test_captions_fix_the_shows_names_and_the_generic_ones(desk):
    from navig_obs.captions import engine, text

    assert text.fix("welcome to night dusk in the cat") == "Welcome to Night Desk in the chat"
    assert engine.event_name() == "desk-captions"


def test_the_air_lease_routes_come_from_the_profile(desk, monkeypatch):
    from navig_obs.commands import air

    monkeypatch.delenv("NAVIG_OBS_AIR_API", raising=False)
    calls = []
    monkeypatch.setattr(air, "http", lambda method, path, **kw: calls.append((method, path)) or {})
    air._lease("tok", True)
    air._switch()
    assert air.api_base() == "https://api.example.test"
    assert calls == [("POST", "/api/air/lease"), ("GET", "/api/air")]
    assert air.vault_paths() == ("night-desk/token", "night-desk/ingest")


def test_a_show_without_an_air_lease_says_so(tmp_path, monkeypatch):
    from navig_obs.commands import air

    f = tmp_path / "bare.json"
    f.write_text(json.dumps(_doc()), encoding="utf-8")
    monkeypatch.setenv(profile_mod.ENV, str(f))
    import typer

    with pytest.raises(typer.Exit):
        air._path("leasePath")


# ── the compatibility layer ──────────────────────────────────────────────────
def test_old_config_keys_and_env_vars_still_answer(monkeypatch):
    old_key = _legacy.CONFIG_KEYS["obs.show.character_event"]
    monkeypatch.setattr("navig_obs.show.settings._cfg_one", lambda k: "beat" if k == old_key else None)
    old_env = _legacy.ENV_VARS["NAVIG_OBS_SHOW_DEPLOY_FEED"]
    monkeypatch.setenv(old_env, "https://old.test/patches")
    s = load_settings()
    assert s.character_event == "beat" and s.deploy_feed == "https://old.test/patches"
    monkeypatch.setenv("NAVIG_OBS_SHOW_DEPLOY_FEED", "https://new.test/patches")
    assert load_settings().deploy_feed == "https://new.test/patches"  # the new name wins


def test_the_old_cursor_file_is_adopted_once(tmp_path):
    old = tmp_path / _legacy._OLD_EVENTS_STATE
    old.write_text('{"since": "2026-10-15T10:00:00Z"}', encoding="utf-8")
    path = _legacy.events_state_path(tmp_path)
    assert path.name == _legacy.EVENTS_STATE and not old.exists()
    assert events.load_state(path).since == "2026-10-15T10:00:00Z"


def test_reading_the_old_cursor_file_renames_nothing(tmp_path):
    old = tmp_path / _legacy._OLD_EVENTS_STATE
    old.write_text('{"since": "x"}', encoding="utf-8")
    assert _legacy.events_state_read_path(tmp_path) == old and old.exists()


def test_old_status_keys_ride_along():
    out = _legacy.with_old_status_keys({"eventsFeed": "u", "eventsSay": True})
    for old, new in _legacy.STATUS_KEYS.items():
        if new in out:
            assert out[old] == out[new]


def test_old_verbs_answer_hidden(monkeypatch):
    res = runner.invoke(obs_app, ["show", "--help"])
    assert "character" in res.output and "events" in res.output and "profile" in res.output
    for old in (*_legacy.VERBS, *_legacy.ACTION_VERBS):
        assert f" {old} " not in res.output  # hidden …
        assert runner.invoke(obs_app, ["show", old, "--help"]).exit_code == 0  # … but answering


def test_the_old_camera_preset_name_still_answers():
    from navig_obs.commands import camera

    for old, new in _legacy.CAMERA_PRESETS.items():
        assert camera.preset_name(old) == new and new in camera.PRESETS


def test_say_json_carries_the_beat_under_both_keys():
    from navig_obs.show import say

    j = say.plan("hi", voiced=False).to_json()
    assert j["character"] == j[_legacy.SAY_JSON_CHARACTER_KEY] == {"act": "speak", "ms": j["ms"], "text": "hi"}


def test_profile_tones_join_the_base_tones(desk):
    from navig_obs.show import say

    assert say.tones() == ("deploy", "game", "live", "guest", "info")


# ── the CLI ──────────────────────────────────────────────────────────────────
def test_profile_check_accepts_a_valid_file():
    res = runner.invoke(obs_app, ["show", "profile", "check", str(PROFILE_FIXTURE), "--json"])
    assert res.exit_code == 0, res.output
    d = json.loads(res.output)
    assert d["ok"] and d["name"] == "Night Desk" and d["actions"] == ["deal"] and d["air"] is True


def test_profile_check_refuses_a_broken_file(tmp_path):
    f = tmp_path / "bad.json"
    f.write_text(json.dumps({"profileVersion": 2}), encoding="utf-8")
    res = runner.invoke(obs_app, ["show", "profile", "check", str(f)])
    assert res.exit_code == 1 and "profileVersion" in res.output


def test_profile_status_names_the_compatibility_profile():
    res = runner.invoke(obs_app, ["show", "profile", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["legacy"] is True


def test_profile_use_copies_then_points_the_config_at_the_copy(tmp_path, monkeypatch):
    monkeypatch.setattr("navig_obs.show.settings.state_dir", lambda: tmp_path)
    calls = []

    def run(argv, **_kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr("shutil.which", lambda n: n)
    res = runner.invoke(obs_app, ["show", "profile", "use", str(PROFILE_FIXTURE)])
    assert res.exit_code == 0, res.output
    dest = tmp_path / "profiles" / "night-desk.json"
    assert dest.read_text(encoding="utf-8") == PROFILE_FIXTURE.read_text(encoding="utf-8")
    assert calls == [["navig", "config", "set", profile_mod.CONFIG_KEY, str(dest)]]


def test_profile_use_refuses_a_broken_file_and_sets_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr("navig_obs.show.settings.state_dir", lambda: tmp_path)
    f = tmp_path / "bad.json"
    f.write_text("[]", encoding="utf-8")
    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("config touched"))
    res = runner.invoke(obs_app, ["show", "profile", "use", str(f)])
    assert res.exit_code == 1 and not (tmp_path / "profiles").exists()


def test_an_action_calls_only_what_the_profile_declares(desk, monkeypatch):
    monkeypatch.setenv("EXAMPLE_SESSION", "tok")
    sent = {}

    class _Res:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def urlopen(req, timeout=0):
        sent.update(url=req.full_url, auth=req.get_header("Authorization"), body=json.loads(req.data))
        return _Res()

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    res = runner.invoke(obs_app, ["show", "action", "deal", "blue-room"])
    assert res.exit_code == 0, res.output
    assert sent == {"url": "https://api.example.test/api/deal", "auth": "Bearer tok", "body": {"slug": "blue-room"}}
    res = runner.invoke(obs_app, ["show", "action", "nuke"])
    assert res.exit_code == 2 and "declares no action" in res.output
