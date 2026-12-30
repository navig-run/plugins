"""The orchestrator: postcondition verification, idempotency and typed failures."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from fakes import FakeNativeApi
from navig_youtube_music import app as appmod
from navig_youtube_music import auth as authmod
from navig_youtube_music import cdp as cdpmod
from navig_youtube_music import events as eventsmod
from navig_youtube_music.api import NativeApi
from navig_youtube_music import writes as writesmod
from navig_youtube_music.errors import TIMEOUT, MusicError
from navig_youtube_music.service import MusicService


def flags_sequence(values):
    """A fake ``_try_flags``: yields the given repeat/shuffle snapshots in order."""

    def next_flags():
        value = values.pop(0) if len(values) > 1 else values[0]
        return value

    return next_flags


def make_service(monkeypatch, fake=None, *, cdp_session=None, token="test-token"):
    from conftest import running_local

    monkeypatch.setattr(appmod, "local_status", lambda: running_local())
    service = MusicService(token=token)
    fake = fake or FakeNativeApi()
    service.api = lambda require_auth=True: fake  # type: ignore[method-assign]
    if cdp_session is not None:
        @contextmanager
        def fake_cdp(*_a, **_k):
            yield cdp_session

        service.cdp = fake_cdp  # type: ignore[method-assign]
    else:
        def no_cdp(*_a, **_k):
            raise MusicError("CDP_UNAVAILABLE", "no debug port")

        service.cdp = no_cdp  # type: ignore[method-assign]
    return service, fake


# ── playback verification ──────────────────────────────────────────────────


def test_play_explicit_id_verifies_the_resulting_track(monkeypatch):
    service, fake = make_service(monkeypatch)
    result = service.play(video_id="FGBhQbmPwH8")
    assert result.data["played"] is True
    assert result.data["track"]["id"] == "FGBhQbmPwH8"
    assert result.verification["track_id"] == "FGBhQbmPwH8"
    assert result.verification["playing"] is True
    assert any(call[0] == "watch" for call in fake.calls)


def test_play_rejects_a_malformed_video_id_before_acting(monkeypatch):
    service, fake = make_service(monkeypatch)
    with pytest.raises(MusicError) as exc:
        service.play(video_id="short")
    assert exc.value.code == "INVALID_INPUT"
    assert fake.calls == []


def test_play_fails_when_the_app_never_switches(monkeypatch):
    service, fake = make_service(monkeypatch)
    fake.fail_next = "watch"
    with pytest.raises(MusicError) as exc:
        service.play(video_id="FGBhQbmPwH8")
    assert exc.value.code == "PLAYBACK_NOT_STARTED"
    assert "did not switch" in exc.value.message


def test_pause_requires_the_app_to_report_paused(monkeypatch):
    service, fake = make_service(monkeypatch)
    fake.playing = True
    result = service.pause()
    assert result.data["playing"] is False

    service, fake = make_service(monkeypatch)
    fake.pause = lambda: {"isPlaying": True}  # app ignores it
    with pytest.raises(MusicError) as exc:
        service.pause()
    assert exc.value.code == "VERIFICATION_FAILED"


def test_toggle_requires_the_state_to_change(monkeypatch):
    service, fake = make_service(monkeypatch)
    fake.playing = False
    result = service.toggle()
    assert result.verification == {"before": False, "after": True}


def test_next_verifies_a_changed_track_and_fails_otherwise(monkeypatch):
    service, fake = make_service(monkeypatch)
    result = service.next()
    assert result.verification["after_track_id"] != result.verification["before_track_id"]

    service, fake = make_service(monkeypatch)
    fake.fail_next = "next"
    with pytest.raises(MusicError) as exc:
        service.next()
    assert exc.value.code == "VERIFICATION_FAILED"


def test_previous_accepts_youtubes_restart_track_behaviour(monkeypatch):
    service, fake = make_service(monkeypatch)
    fake.progress = 42.0
    result = service.previous()
    assert result.data["behavior"] == "restart_track"
    assert result.verification["restarted"] is True

    service, fake = make_service(monkeypatch)
    fake.progress = 1.0
    result = service.previous()
    assert result.data["behavior"] == "previous_track"
    assert result.verification["after_track_id"] != result.verification["before_track_id"]


def test_seek_is_verified_within_tolerance(monkeypatch):
    service, fake = make_service(monkeypatch)
    result = service.seek(30)
    assert abs(result.data["position_seconds"] - 30) <= 2.5
    assert result.verification["tolerance_seconds"] == 2.5


def test_seek_beyond_the_track_is_rejected(monkeypatch):
    service, fake = make_service(monkeypatch)
    with pytest.raises(MusicError) as exc:
        service.seek(5000)
    assert exc.value.code == "INVALID_INPUT"


def test_relative_seek_adds_to_the_current_position(monkeypatch):
    service, fake = make_service(monkeypatch)
    fake.progress = 20.0
    result = service.seek(relative=15)
    assert abs(result.data["position_seconds"] - 35) <= 2.5


def test_volume_is_verified_by_reading_it_back(monkeypatch):
    service, fake = make_service(monkeypatch)
    result = service.volume(42)
    assert result.data["volume"] == 42
    assert result.verification == {"requested": 42, "read_back": 42}

    service, fake = make_service(monkeypatch)
    fake.volume = lambda level: 42  # app accepts but does not apply
    with pytest.raises(MusicError) as exc:
        service.volume(42)
    assert exc.value.code == "VERIFICATION_FAILED"


def test_volume_range_is_validated(monkeypatch):
    service, _ = make_service(monkeypatch)
    with pytest.raises(MusicError) as exc:
        service.volume(101)
    assert exc.value.code == "INVALID_INPUT"


def test_mute_remembers_and_restores_the_level(monkeypatch):
    service, fake = make_service(monkeypatch)
    fake.volume_level = 73
    muted = service.mute(True)
    assert muted.data["muted"] is True
    assert fake.volume_level == 0
    unmuted = service.mute(False)
    assert unmuted.data["volume"] == 73


def test_like_verifies_state_and_detects_user_interference(monkeypatch):
    service, fake = make_service(monkeypatch)
    result = service.like(True)
    assert result.data["liked"] is True

    service, fake = make_service(monkeypatch)
    original = fake.like

    def like_and_switch(value):
        original(value)
        fake.track_id = "someOtherTrack"
        return True

    fake.like = like_and_switch
    with pytest.raises(MusicError) as exc:
        service.like(True)
    assert exc.value.code == "USER_INTERFERENCE"


def test_repeat_sets_the_exact_mode_from_the_page(monkeypatch):
    service, fake = make_service(monkeypatch)
    service._try_flags = flags_sequence([{"repeat": "NONE"}, {"repeat": "NONE"},
                                         {"repeat": "ALL"}])
    result = service.repeat("all")
    assert result.verification["exact_mode"] == "ALL"


def test_repeat_degrades_honestly_without_cdp(monkeypatch):
    service, fake = make_service(monkeypatch)
    service._try_flags = lambda: None
    result = service.repeat("one")
    assert result.verification["degraded"] is True
    assert result.warnings


def test_shuffle_verifies_the_exact_state(monkeypatch):
    service, fake = make_service(monkeypatch)
    service._try_flags = flags_sequence([{"shuffle": False}, {"shuffle": False},
                                         {"shuffle": True}])
    result = service.shuffle(True)
    assert result.verification["exact_state"] is True


# ── queue ──────────────────────────────────────────────────────────────────


def test_queue_add_is_idempotent_by_video_id(monkeypatch):
    service, fake = make_service(monkeypatch)
    fake.queue_items = [{"index": 0, "videoId": "FGBhQbmPwH8", "title": "One More Time"}]
    result = service.queue_add(video_id="FGBhQbmPwH8")
    assert result.data["added"] == []
    assert result.data["skipped"][0]["reason"] == "already in queue"
    assert not any(call[0] == "queue_add" for call in fake.calls), "no duplicate request is sent"


def test_queue_add_reports_a_canonical_counterpart_mapping(monkeypatch):
    service, fake = make_service(monkeypatch)
    fake.queue_counterpart = {"FGBhQbmPwH8": "CNTRPRT0001"}
    result = service.queue_add(video_id="FGBhQbmPwH8")
    assert result.data["added"][0]["queued_video_id"] == "CNTRPRT0001"
    assert result.data["added"][0]["matched_by"] in {"count", "title"}
    assert result.verification["counterpart_mapping"] is True
    assert result.warnings, "the substitution is reported, not hidden"


def test_queue_add_fails_when_the_item_never_appears(monkeypatch):
    service, fake = make_service(monkeypatch)
    fake.fail_next = "queue_add"
    with pytest.raises(MusicError) as exc:
        service.queue_add(video_id="FGBhQbmPwH8")
    assert exc.value.code == "VERIFICATION_FAILED"


def test_queue_clear_needs_confirmation(monkeypatch):
    service, fake = make_service(monkeypatch)
    with pytest.raises(MusicError) as exc:
        service.queue_clear(confirm=False)
    assert exc.value.code == "DESTRUCTIVE_CONFIRMATION_REQUIRED"
    assert fake.calls == []


def test_queue_clear_respects_the_policy_switch(monkeypatch):
    service, fake = make_service(monkeypatch)
    monkeypatch.setenv("NAVIG_YOUTUBE_MUSIC_ALLOW_DESTRUCTIVE", "false")
    with pytest.raises(MusicError) as exc:
        service.queue_clear(confirm=True)
    assert exc.value.code == "PERMISSION_DENIED"


def test_queue_clear_verifies_the_empty_queue(monkeypatch):
    service, fake = make_service(monkeypatch)
    result = service.queue_clear(confirm=True)
    assert result.data["remaining"] == 0


# ── transport selection / status ───────────────────────────────────────────


def test_search_without_cdp_is_a_typed_transport_failure(monkeypatch):
    service, _ = make_service(monkeypatch)
    with pytest.raises(MusicError) as exc:
        service.search("daft punk")
    assert exc.value.code == "CDP_UNAVAILABLE"


def test_capabilities_degrade_cdp_reads_but_keep_control(monkeypatch):
    service, fake = make_service(monkeypatch)
    monkeypatch.setattr(NativeApi, "root", lambda self: {"name": "YTMDesktop2 Api",
                                                        "authRequired": True})
    monkeypatch.setattr(NativeApi, "state", lambda self: fake.state())
    monkeypatch.setattr(cdpmod, "verify", lambda port: (_ for _ in ()).throw(
        MusicError("CDP_UNAVAILABLE", "down")))
    document = service.capabilities()
    statuses = {row["id"]: row["status"] for row in document["capabilities"]}
    assert statuses["play"] == "available"
    assert statuses["search"] == "degraded"


def test_now_without_a_track_is_null_but_required_is_an_error(monkeypatch):
    service, fake = make_service(monkeypatch)
    fake.track = lambda: None
    payload = service.now(required=False)
    assert payload["track"] is None
    with pytest.raises(MusicError) as exc:
        service.now(required=True)
    assert exc.value.code == "NO_ACTIVE_TRACK"


def test_doctor_reports_checks_and_never_crashes(monkeypatch):
    service, fake = make_service(monkeypatch)
    monkeypatch.setattr(appmod, "exposure", lambda port: {
        "verified": True, "addresses": ["127.0.0.1"], "scope": "loopback", "loopback_only": True,
    })
    monkeypatch.setattr(appmod, "cdp_is_app", lambda port, timeout=1.5: True)
    monkeypatch.setattr(cdpmod, "verify", lambda port: {"page": {"url": "https://music.youtube.com/"}})
    monkeypatch.setattr(NativeApi, "state", lambda self: fake.state())
    monkeypatch.setattr(NativeApi, "root", lambda self: {"authRequired": True})
    from fakes import FakeVault
    monkeypatch.setattr(authmod, "_vault", lambda: FakeVault())
    report = service.doctor()
    assert isinstance(report["checks"], list)
    assert report["checks"]
    assert isinstance(report["ok"], bool)
    assert "api exposure" in {check["check"] for check in report["checks"]}


def test_selftest_is_read_only_and_reports_checks(monkeypatch):
    service, fake = make_service(monkeypatch)
    monkeypatch.setattr(NativeApi, "root", lambda self: {"name": "YTMDesktop2 Api",
                                                        "authRequired": True})
    monkeypatch.setattr(NativeApi, "state", lambda self: fake.state())
    monkeypatch.setattr(NativeApi, "track", lambda self: fake.track())
    monkeypatch.setattr(NativeApi, "queue", lambda self: fake.queue())
    monkeypatch.setattr(eventsmod, "observe_once", lambda port, token, timeout=6.0: [])
    # The selftest's CDP identity check must not depend on a real app running on this box.
    monkeypatch.setattr(cdpmod, "verify", lambda port: {"browser": "Chrome/150", "verified": True})
    report = service.selftest()
    assert report["ok"] is True
    assert not any(call[0] in {"play", "pause", "next", "queue_add", "queue_clear"}
                   for call in fake.calls), "selftest must not mutate anything"


# ── v1.5.1: adding to a brand-new (empty) playlist ─────────────────────────


class _CdpStub:
    def verify_page(self):
        return {"ok": True}


def test_playlist_add_tolerates_an_empty_playlist_precheck(monkeypatch):
    """A new playlist has no rows to wait for; the save is the real verification."""
    service, _fake = make_service(monkeypatch, cdp_session=_CdpStub())
    monkeypatch.setattr(service, "_resolve_library_playlist_id", lambda name: "PLNEW")
    monkeypatch.setattr(
        service,
        "resolve",
        lambda query, kind="song": SimpleNamespace(candidate=SimpleNamespace(title="Strange")),
    )
    monkeypatch.setattr(
        service,
        "play",
        lambda query: SimpleNamespace(
            data={"track": {"title": "Strange", "id": "sQdBs8-hJJU"}},
            verification={"verified": True},
        ),
    )
    calls = {"rows": 0}

    def fake_rows(session, *, playlist_id):
        calls["rows"] += 1
        if calls["rows"] == 1:
            raise MusicError(TIMEOUT, "no rows yet")
        return ["Strange"]

    monkeypatch.setattr(writesmod, "playlist_track_rows", fake_rows)
    monkeypatch.setattr(
        writesmod, "save_current_track_to_playlist", lambda session, name: {"dialog": True}
    )
    result = service.playlist_add("Strange", "NAVIG Import Live")
    assert result.verification["verified"] is True
    assert result.data["playlist_id"] == "PLNEW"
    assert calls["rows"] >= 2
