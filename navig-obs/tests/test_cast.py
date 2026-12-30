"""The show profile's cast: more speakers than the host.

A cast member speaks through its OWN page event with its OWN voices, and shows
the toast card only when it asks for one (an anchor captions herself).
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_obs.commands.obs import obs_app
from navig_obs.show import profile as profile_mod
from navig_obs.show import say as say_mod
from navig_obs.show import voices
from navig_obs.show.settings import ShowSettings

runner = CliRunner()

ANCHOR = {
    "event": "anchor",
    "card": False,
    "voices": {
        "en": {
            "provider": "elevenlabs",
            "voice": "bella-id",
            "fallback": [{"provider": "edge", "voice": "en-US-AriaNeural"}],
        },
        "fr": {"provider": "elevenlabs", "voice": "bella-id"},
    },
    "style": {"en": "A calm news anchor."},
}


def _doc(**over):
    return {"profileVersion": 1, **over}


@pytest.fixture
def show(tmp_path, monkeypatch):
    """A show with a host (the default voices) and one cast member."""
    path = tmp_path / "show.json"
    path.write_text(
        json.dumps(
            _doc(
                name="Cast Show",
                events={"character": "host"},
                voices={"en": {"provider": "mimo", "voice": "Dean"}},
                cast={"anchor": ANCHOR},
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(profile_mod.ENV, str(path))
    monkeypatch.setattr("navig_obs.show.settings._cfg_one", lambda _k: None)
    profile_mod.reset_cache()
    return profile_mod.active()


class Recorder:
    def __init__(self):
        self.calls: list[tuple[str, dict | None]] = []

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def request(self, rtype: str, data: dict | None = None) -> dict:
        self.calls.append((rtype, data))
        return {}


# ── the profile contract ─────────────────────────────────────────────────────
def test_the_cast_is_read_from_the_profile(show):
    member = show.cast["anchor"]
    assert member["event"] == "anchor"
    assert member["card"] is False
    assert member["voices"]["en"]["voice"] == "bella-id"


@pytest.mark.parametrize(
    ("cast", "msg"),
    [
        ({"anchor": {"card": True}}, "cast.anchor.event is required"),
        ({"anchor": {"event": "bad name!"}}, "cast.anchor.event"),
        ({"anchor": {"event": "a", "voices": {"english": {}}}}, "two-letter"),
        ({"anchor": {"event": "a", "style": {"english": "x"}}}, "two-letter"),
        ({"bad name!": {"event": "a"}}, "cast.bad name!"),
    ],
)
def test_a_broken_cast_member_is_refused_with_where(cast, msg):
    with pytest.raises(profile_mod.ProfileError, match=msg):
        profile_mod.parse(_doc(cast=cast))


def test_unknown_cast_keys_are_warnings():
    p = profile_mod.parse(_doc(cast={"anchor": {"event": "a", "later": 1}}))
    assert any("cast.anchor.later" in w for w in p.warnings)


def test_card_defaults_to_off():
    p = profile_mod.parse(_doc(cast={"anchor": {"event": "a"}}))
    assert p.cast["anchor"]["card"] is False


# ── the voices ───────────────────────────────────────────────────────────────
def test_a_cast_member_speaks_with_its_own_voices():
    table = voices.cast_defaults(ANCHOR)
    assert (table["en"].provider, table["en"].voice) == ("elevenlabs", "bella-id")
    assert table["en"].style == "A calm news anchor."
    assert table["en"].fallback == (voices.Voice("edge", "en-US-AriaNeural"),)
    # A language the member does not name falls to the free Edge voice, never
    # to the host's voice (which may be another character entirely).
    assert table["ru"] == voices.SAFETY["ru"]


def test_the_hosts_legacy_one_voice_settings_never_apply_to_the_cast():
    s = ShowSettings(say_provider="mimo", say_voice="Dean")
    _, host = say_mod.voice_for(s, "en")
    _, anchor = say_mod.voice_for(s, "en", member=ANCHOR)
    assert (host.provider, host.voice) == ("mimo", "Dean")
    assert (anchor.provider, anchor.voice) == ("elevenlabs", "bella-id")


def test_a_line_flag_still_overrides_the_cast_voice():
    _, v = say_mod.voice_for(
        ShowSettings(), "fr", provider="edge", voice="fr-FR-DeniseNeural", member=ANCHOR
    )
    assert (v.provider, v.voice) == ("edge", "fr-FR-DeniseNeural")


def test_the_plan_carries_the_members_fallbacks():
    p = say_mod.plan_for(ShowSettings(), "Good evening.", lang="en", member=ANCHOR)
    assert (p.provider, p.voice) == ("elevenlabs", "bella-id")
    assert [f.voice for f in p.fallbacks][:1] == ["en-US-AriaNeural"]


# ── performing ───────────────────────────────────────────────────────────────
def _events(rec: Recorder) -> list[str]:
    return [
        d["requestData"]["event_name"]
        for _t, d in rec.calls
        if d and "requestData" in d
    ]


def test_perform_without_a_card_speaks_through_the_members_event_only():
    rec = Recorder()
    p = say_mod.plan("Good evening.", voiced=False)
    say_mod.perform(
        rec,
        p,
        toast_event="toast",
        character_event="anchor",
        cue_input="Cue",
        card=False,
    )
    assert _events(rec) == ["anchor"]
    payload = rec.calls[0][1]["requestData"]["event_data"]
    assert payload["act"] == "speak" and payload["text"] == "Good evening."


def test_perform_keeps_the_card_by_default():
    rec = Recorder()
    p = say_mod.plan("Deployed.", voiced=False)
    say_mod.perform(
        rec, p, toast_event="toast", character_event="host", cue_input="Cue"
    )
    assert _events(rec) == ["toast", "host"]


# ── the command ──────────────────────────────────────────────────────────────
def test_say_dry_run_names_the_speaker_and_its_voice(show):
    r = runner.invoke(
        obs_app,
        [
            "show",
            "say",
            "Good evening.",
            "--character",
            "anchor",
            "--lang",
            "en",
            "--dry-run",
            "--json",
        ],
    )
    assert r.exit_code == 0, r.output
    data = json.loads(r.output)
    assert data["castMember"] == "anchor" and data["event"] == "anchor"
    assert set(data["character"]) >= {"act", "ms", "text"}  # the beat, not the speaker's name
    assert data["card"] is False
    assert (data["provider"], data["voice"]) == ("elevenlabs", "bella-id")


def test_say_refuses_a_character_the_show_does_not_have(show):
    r = runner.invoke(
        obs_app, ["show", "say", "Hi", "--character", "ghost", "--dry-run"]
    )
    assert r.exit_code == 2
    assert "anchor" in r.output
