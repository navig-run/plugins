"""Live smoke test against the installed YouTube Music app — read-only, opt-in.

Run with ``NAVIG_YOUTUBE_MUSIC_LIVE=1 pytest tests/test_live.py`` on the operator's machine.
It only READS: status, capabilities, now-playing and the event socket. No playback mutation,
no queue change — a failing CI must never move the operator's music.

The distinction matters for the mission report: these tests prove the real app is reachable and
the JSON shape is real; the unit suite proves the logic. Nothing here is mocked, and nothing
here is claimed when the suite is skipped.
"""

from __future__ import annotations

import os

import pytest

from navig_youtube_music import app as appmod
from navig_youtube_music import auth
from navig_youtube_music.service import MusicService

LIVE = os.environ.get("NAVIG_YOUTUBE_MUSIC_LIVE") == "1"
pytestmark = pytest.mark.skipif(not LIVE, reason="set NAVIG_YOUTUBE_MUSIC_LIVE=1 to run live")


@pytest.fixture(scope="module")
def service():
    svc = MusicService()
    local = appmod.local_status()
    if not local["installed"] or not local["running"]:
        pytest.fail("live suite enabled but the YouTube Music app is not installed/running")
    return svc


def test_app_identity_is_the_expected_product(service):
    local = appmod.local_status()
    exe = local["exe"]
    assert exe["exists"] is True
    assert "youtube music" in (exe["product"] or "").lower()
    assert exe["version"], "the exe version resource must be readable"
    assert local["main_pid"]


def test_api_identity_and_exposure_are_verified(service):
    facts = service.facts(probe_cdp=False)
    assert facts.api_verified is True
    assert facts.token_present is True, "run `navig music attach` before the live suite"
    assert facts.token_valid is True
    root = service.api().root()
    assert root["name"] == "YTMDesktop2 Api"


def test_cdp_endpoint_is_the_app(service):
    if not service.cdp_port:
        pytest.skip("the app was launched without a CDP port")
    evidence = service.facts(probe_cdp=True)
    assert evidence.cdp_verified is True


def test_now_playing_is_structured(service):
    payload = service.now(required=False)
    assert set(payload) >= {"track", "state"}
    assert "playing" in payload["state"]
    if payload["track"]:
        assert payload["track"]["id"]
        assert payload["track"]["title"]


def test_capabilities_are_honest_about_unsupported_actions(service):
    document = service.capabilities()
    assert document["all_available"] is False
    by_id = {row["id"]: row for row in document["capabilities"]}
    assert by_id["play"]["status"] in {"available", "authentication_required", "offline"}
    assert by_id["queue_remove"]["status"] == "unsupported"
    assert by_id["remote_cloud_api"]["status"] == "unsupported"


def test_doctor_passes_required_checks(service):
    report = service.doctor()
    required_failures = [
        check for check in report["checks"] if not check["ok"] and not check["warn"]
    ]
    assert required_failures == [], required_failures


def test_event_stream_delivers_normalized_events(service):
    if not auth.load_token():
        pytest.skip("not paired")
    observed = []
    for event in service.watch(duration=4.0, max_events=3):
        observed.append(event)
        if len(observed) >= 3:
            break
    # The app sends the current track and state on connect; one of the two must arrive.
    assert observed, "the native API event socket sent nothing"
    assert all(event.schema_version == "1.0" for event in observed)
