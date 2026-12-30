"""Playback events: normalization, dedupe, bounded retention."""

from __future__ import annotations

import json
import os
import time

from navig_youtube_music import events as eventsmod


def track_message(video_id="aaa", title="Song"):
    return {
        "event": "track:change",
        "data": [{"video": {"videoId": video_id, "title": title, "author": "Artist",
                            "lengthSeconds": "100"}, "music": {"album": "Album"}}],
    }


def state_message(track_id="aaa", playing=True, progress=0.0, duration=100.0):
    return {
        "event": "track:state",
        "data": [{"id": track_id, "playing": playing, "progress": progress,
                  "duration": duration, "percentage": 0}],
    }


def test_track_change_is_normalized_once():
    normalizer = eventsmod.EventNormalizer()
    first = normalizer.feed(track_message())
    again = normalizer.feed(track_message())
    assert [event.type for event in first] == ["track_changed"]
    assert first[0].data["id"] == "aaa"
    assert first[0].data["album"] == "Album"
    assert again == [], "the same push is not reported twice"


def test_play_state_transitions_become_semantic_events():
    normalizer = eventsmod.EventNormalizer()
    assert normalizer.feed(state_message(playing=False)) == []
    started = normalizer.feed(state_message(playing=True, progress=1))
    assert [event.type for event in started] == ["playback_started"]
    paused = normalizer.feed(state_message(playing=False, progress=50))
    assert [event.type for event in paused] == ["playback_paused"]
    finished = normalizer.feed(state_message(playing=True, progress=99))
    finished = normalizer.feed(state_message(playing=False, progress=100))
    assert [event.type for event in finished] == ["playback_finished"]


def test_track_id_change_in_state_is_a_track_change():
    normalizer = eventsmod.EventNormalizer()
    normalizer.feed(state_message(track_id="aaa", playing=False))
    changed = normalizer.feed(state_message(track_id="bbb", playing=False))
    assert [event.type for event in changed] == ["track_changed"]
    assert changed[0].data["track_id"] == "bbb"


def test_unknown_and_malformed_messages_are_ignored():
    normalizer = eventsmod.EventNormalizer()
    assert normalizer.feed("not a dict") == []
    assert normalizer.feed({"event": "unknown", "data": []}) == []
    assert normalizer.feed({"event": "track:change", "data": [{}]}) == []


def test_event_ids_are_stable_and_unique_per_event():
    a = eventsmod.Event("track_changed", {"id": "aaa", "timestamp": "t"}, timestamp="t")
    b = eventsmod.Event("track_changed", {"id": "bbb"}, timestamp="t")
    assert a.id == eventsmod.Event("track_changed", {"id": "aaa"}, timestamp="t").id
    assert a.id != b.id
    assert len(a.id) == 16


def test_event_log_appends_reads_and_prunes(tmp_path):
    log = eventsmod.EventLog(tmp_path)
    old = tmp_path / "events-20000101.jsonl"
    old.write_text("{}\n", encoding="utf-8")
    event = eventsmod.Event("track_changed", {"id": "aaa", "title": "Song"})
    path = log.append(event)
    os_time = time.time() - eventsmod.RETENTION_DAYS * 86400 - 3600
    os.utime(old, (os_time, os_time))
    rows = [row for row in log.read() if row.get("type")]
    assert [row["type"] for row in rows] == ["track_changed"]
    assert rows[0]["schema_version"] == "1.0"
    assert log.prune() == [str(old)]
    assert log.stats()["files"] == 1
    assert path.endswith(".jsonl")


def test_event_log_read_honours_since_and_limit(tmp_path):
    log = eventsmod.EventLog(tmp_path)
    log.append(eventsmod.Event("track_changed", {"id": "a"}, timestamp="2026-01-01T00:00:00.000Z"))
    log.append(eventsmod.Event("track_changed", {"id": "b"}, timestamp="2026-01-02T00:00:00.000Z"))
    rows = log.read(since="2026-01-02T00:00:00.000Z")
    assert [row["data"]["id"] for row in rows] == ["b"]
    assert len(log.read(limit=1)) == 1


def test_recording_is_opt_in():
    assert eventsmod.recording_enabled(False) is False
    assert eventsmod.recording_enabled(True) is True


def test_observe_once_normalizes_the_initial_pushes(monkeypatch):
    class FakeWS:
        def __init__(self):
            self.messages = [json.dumps(track_message()), json.dumps(state_message())]

        def recv(self, timeout=None):
            if not self.messages:
                raise TimeoutError
            return self.messages.pop(0)

        def close(self):
            pass

    monkeypatch.setattr(eventsmod, "_connect", lambda port, token: FakeWS())
    observed = eventsmod.observe_once(13091, "token", timeout=2.0)
    assert [row["type"] for row in observed] == ["track_changed", "playback_started"]


def test_connection_events_carry_retry_information():
    event = eventsmod._connection_event("connection_lost", 2, 0)
    assert event.type == "connection_lost"
    assert event.data["attempt"] == 2
    assert event.data["retry_in_seconds"] == 1.0
