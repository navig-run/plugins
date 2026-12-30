"""A cast member reads the show's streams, and radio segments fill the air.

`cast.X.reads` hands the host's spoken events/deploys/segments to that member;
`segments` reads the next feed's piece every few minutes while on air.
"""

from __future__ import annotations

import asyncio
import json
import random

import pytest

from navig_obs.show import profile as profile_mod
from navig_obs.show import segments
from navig_obs.show.bridge import ShowBridge
from navig_obs.show.settings import ShowSettings

ANCHOR = {
    "event": "anchor",
    "card": False,
    "voices": {"en": {"provider": "edge", "voice": "en-US-AriaNeural"}},
    "reads": ["events", "deploys", "segments"],
}
SEGMENTS = {
    "speaker": "anchor",
    "everyMinutes": 6,
    "feeds": [
        {
            "url": "https://tales.test/whisper?locale={lang}",
            "text": "line",
            "kicker": {"en": "THE TALE"},
        },
        {
            "url": "https://grid.test/today",
            "needs": ["missions"],
            "say": {
                "en": "Today: {missions} missions, {joins} new citizens.",
                "fr": "Aujourd'hui : {missions} missions.",
            },
        },
    ],
}


def _doc(**over):
    return {"profileVersion": 1, **over}


@pytest.fixture
def show(tmp_path, monkeypatch):
    path = tmp_path / "show.json"
    path.write_text(
        json.dumps(
            _doc(
                events={"character": "host"}, cast={"anchor": ANCHOR}, segments=SEGMENTS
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
        if rtype == "GetCurrentSceneCollection":
            return {"currentSceneCollectionName": "SHOW (en)"}
        return {}


def _events(rec: Recorder) -> list[str]:
    return [
        d["requestData"]["event_name"]
        for t, d in rec.calls
        if t == "CallVendorRequest" and d and "requestData" in d
    ]


def _payloads(rec: Recorder, name: str) -> list[dict]:
    return [
        d["requestData"]["event_data"]
        for t, d in rec.calls
        if t == "CallVendorRequest" and d and d["requestData"]["event_name"] == name
    ]


def _bridge(tmp_path, rec, docs: dict[str, object]):
    def fetch(url: str):
        for prefix, doc in docs.items():
            if url.startswith(prefix):
                if isinstance(doc, Exception):
                    raise doc
                return doc
        raise AssertionError(f"unexpected fetch {url}")

    def prep(p):
        p.ms, p.clip = 1500, None
        return p

    return ShowBridge(
        ShowSettings(
            enabled=True,
            deploy_feed="",
            events_feed="",
            say_on_air_only=False,
            cues_file=tmp_path / "none.json",
        ),
        client_factory=lambda: rec,
        fetcher=fetch,
        state_path=tmp_path / "st.json",
        voice_prepare=prep,
    )


# ── pure helpers ─────────────────────────────────────────────────────────────
def test_extract_walks_paths_lists_and_wildcards():
    doc = {"data": [{"text": "a"}, {"text": "b"}], "line": "the tale"}
    assert segments.extract(doc, "line") == "the tale"
    assert segments.extract(doc, "data.1.text") == "b"
    assert segments.extract(doc, "data.*.text", random.Random(0)) in ("a", "b")
    assert segments.extract(doc, "data.9.text") is None
    assert segments.extract(doc, "missing") is None
    assert segments.extract({"x": 3}, "x") is None  # only text is read aloud


def test_fill_names_numbers_and_skips_a_quiet_day():
    doc = {"missions": 3, "joins": 5, "nested": {"n": 2}}
    assert segments.fill("{missions} done, {nested.n} more", doc) == "3 done, 2 more"
    assert segments.fill("{missions} done", {"missions": 0}, needs=["missions"]) is None
    assert segments.fill("{nope} done", doc) is None


def test_piece_prefers_the_stage_languages_sentence():
    item = SEGMENTS["feeds"][1]
    doc = {"missions": 4, "joins": 1}
    assert segments.piece(item, doc, "fr") == "Aujourd'hui : 4 missions."
    assert (
        segments.piece(item, doc, "ru") == "Today: 4 missions, 1 new citizens."
    )  # English fallback


def test_trim_ends_on_a_sentence():
    long = "First sentence here. " * 40
    out = segments.trim(long, limit=100)
    assert len(out) <= 100 and out.endswith(".")


def test_state_rotates_and_never_repeats_a_recent_piece():
    st = segments.remember({}, "a tale", 2)
    assert segments.next_index(st, 2) == 1
    assert not segments.fresh(st, "A TALE")
    assert segments.fresh(st, "another")


# ── the profile contract ─────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("doc", "msg"),
    [
        (_doc(cast={"a": {"event": "a", "reads": ["weather"]}}), "reads"),
        (_doc(segments={"speaker": "ghost", "feeds": []}), "not a cast member"),
        (_doc(segments={"everyMinutes": 1}), "everyMinutes"),
        (
            _doc(segments={"feeds": [{"url": "https://x.test"}]}),
            "needs a url and either",
        ),
        (_doc(segments={"feeds": [{"url": "http://x.test", "text": "t"}]}), "https"),
    ],
)
def test_a_broken_segment_or_reads_is_refused(doc, msg):
    with pytest.raises(profile_mod.ProfileError, match=msg):
        profile_mod.parse(doc)


def test_the_reader_of_a_stream(show):
    assert show.reader("events")["event"] == "anchor"
    assert profile_mod.parse(_doc()).reader("events") is None


# ── the bridge ───────────────────────────────────────────────────────────────
def test_a_segment_is_read_by_its_speaker_without_a_card(show, tmp_path):
    rec = Recorder()
    b = _bridge(
        tmp_path,
        rec,
        {
            "https://tales.test": {"line": "Once, a city lit itself."},
            "https://grid.test": {"missions": 0},
        },
    )
    said = asyncio.run(b.segment_once())
    assert said == "Once, a city lit itself."
    assert _events(rec) == ["anchor"]  # her page event, and no toast card
    assert _payloads(rec, "anchor")[0]["text"] == "Once, a city lit itself."


def test_a_quiet_feed_passes_its_turn_and_a_repeat_is_skipped(show, tmp_path):
    rec = Recorder()
    docs = {
        "https://tales.test": {"line": "The same tale."},
        "https://grid.test": {"missions": 0},
    }
    b = _bridge(tmp_path, rec, docs)
    assert asyncio.run(b.segment_once()) == "The same tale."
    # Next turn: the briefing has nothing (0 missions), the tale is a repeat.
    assert asyncio.run(b.segment_once()) is None
    docs["https://grid.test"] = {"missions": 2, "joins": 3}
    assert asyncio.run(b.segment_once()) == "Today: 2 missions, 3 new citizens."


def test_an_unreachable_feed_never_stops_the_show(show, tmp_path):
    rec = Recorder()
    b = _bridge(
        tmp_path,
        rec,
        {
            "https://tales.test": RuntimeError("down"),
            "https://grid.test": {"missions": 1, "joins": 0},
        },
    )
    assert asyncio.run(b.segment_once()) == "Today: 1 missions, 0 new citizens."


def test_the_events_reader_speaks_the_civic_lines(show, tmp_path, monkeypatch):
    rec = Recorder()
    b = _bridge(tmp_path, rec, {})
    b.settings = ShowSettings(enabled=True, events_say=True, say_on_air_only=False)
    plan = {}

    async def fake_say(p, member=None):
        plan["member"] = member
        plan["text"] = p.text
        return True

    monkeypatch.setattr(b, "say", fake_say)
    monkeypatch.setattr(
        "navig_obs.show.events.line", lambda ev, lang: "A city ignited."
    )
    monkeypatch.setattr(
        "navig_obs.show.events.diff", lambda prev, doc: ([{"kind": "ignition"}], {})
    )
    monkeypatch.setattr("navig_obs.show.events.save_state", lambda path, state: None)
    monkeypatch.setattr(b, "_fetcher", lambda url: {})
    asyncio.run(b.poll_events_once())
    assert plan["member"]["event"] == "anchor"
    assert plan["text"] == "A city ignited."


def test_a_long_or_oddly_spaced_segment_is_not_read_twice(show, tmp_path):
    rec = Recorder()
    docs = {
        "https://tales.test": {"line": "A  city\n lit itself. " * 40},  # trimmed in both ways
        "https://grid.test": {"missions": 0},
    }
    b = _bridge(tmp_path, rec, docs)
    assert asyncio.run(b.segment_once())
    assert asyncio.run(b.segment_once()) is None
