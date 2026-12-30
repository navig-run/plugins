"""Edge voice failover — a refused line is read by another voice of its language.

Measured 2026-12-14 from two networks: Edge answered every Russian line for
ru-RU-SvetlanaNeural with "No audio was received", while ru-RU-DmitryNeural read
most of them (and refused some, then read the same line a second later).
Svetlana was the Russian default, so Russian replies were silent.
"""

from __future__ import annotations

import asyncio
import sys
import types

import pytest
from navig_audio.voice import catalog as vc
from navig_audio.voice import tts as tts_mod
from navig_audio.voice.tts import TTS, TTSProvider


class NoAudioReceived(Exception):
    pass


@pytest.fixture(autouse=True)
def _fresh_memory():
    tts_mod._edge_refused_at.clear()
    yield
    tts_mod._edge_refused_at.clear()


def _fake_edge(monkeypatch, outcomes):
    """``outcomes``: voice -> list of results per call (True = audio, else an exception)."""
    calls: list[str] = []

    class Communicate:
        def __init__(self, text, voice, **kwargs):  # noqa: ANN001, ANN003
            self.voice = voice

        async def save(self, path):  # noqa: ANN001
            calls.append(self.voice)
            queue = outcomes.get(self.voice, [True])
            outcome = queue.pop(0) if len(queue) > 1 else queue[0]
            if outcome is True:
                with open(path, "wb") as fh:
                    fh.write(b"ID3audio")
                return
            raise outcome

    monkeypatch.setitem(sys.modules, "edge_tts", types.SimpleNamespace(Communicate=Communicate))
    return calls


def _say(tmp_path, voice):
    return asyncio.run(TTS()._synthesize_edge("Погода в Москве.", voice, tmp_path / "out.mp3"))


def test_dmitry_is_the_default_russian_voice():
    assert vc.default_voice(TTSProvider.EDGE, "ru") == "ru-RU-DmitryNeural"


def test_a_refused_voice_hands_the_line_to_its_sibling(monkeypatch, tmp_path):
    calls = _fake_edge(monkeypatch, {"ru-RU-SvetlanaNeural": [NoAudioReceived("No audio was received.")]})
    result = _say(tmp_path, "ru-RU-SvetlanaNeural")
    assert result.success
    assert result.voice == "ru-RU-DmitryNeural"  # the route reports the voice that spoke
    assert calls == ["ru-RU-SvetlanaNeural", "ru-RU-DmitryNeural"]


def test_a_voice_that_refused_recently_is_tried_last(monkeypatch, tmp_path):
    calls = _fake_edge(monkeypatch, {"ru-RU-SvetlanaNeural": [NoAudioReceived("No audio was received.")]})
    _say(tmp_path, "ru-RU-SvetlanaNeural")
    calls.clear()
    result = _say(tmp_path, "ru-RU-SvetlanaNeural")
    assert result.success and calls == ["ru-RU-DmitryNeural"]  # no second wait on Svetlana


def test_a_transient_refusal_is_retried(monkeypatch, tmp_path):
    refused = NoAudioReceived("No audio was received.")
    calls = _fake_edge(
        monkeypatch,
        {
            "ru-RU-DmitryNeural": [refused, True],
            "ru-RU-SvetlanaNeural": [refused],
        },
    )
    result = _say(tmp_path, "ru-RU-DmitryNeural")
    assert result.success and result.voice == "ru-RU-DmitryNeural"
    assert calls == ["ru-RU-DmitryNeural", "ru-RU-SvetlanaNeural", "ru-RU-DmitryNeural"]


def test_a_refused_language_fails_after_a_bounded_number_of_tries(monkeypatch, tmp_path):
    refused = NoAudioReceived("No audio was received.")
    calls = _fake_edge(monkeypatch, {"ru-RU-DmitryNeural": [refused], "ru-RU-SvetlanaNeural": [refused]})
    result = _say(tmp_path, "ru-RU-DmitryNeural")
    assert not result.success
    assert "No audio was received" in (result.error or "")
    assert len(calls) == 4  # two voices, two passes — seconds, not minutes


def test_a_network_error_is_not_retried_with_other_voices(monkeypatch, tmp_path):
    calls = _fake_edge(monkeypatch, {"ru-RU-DmitryNeural": [OSError("Cannot connect to host")]})
    result = _say(tmp_path, "ru-RU-DmitryNeural")
    assert not result.success and calls == ["ru-RU-DmitryNeural"]


def test_failover_never_crosses_language(monkeypatch, tmp_path):
    refused = NoAudioReceived("No audio was received.")
    calls = _fake_edge(monkeypatch, {"fr-FR-DeniseNeural": [refused], "fr-FR-HenriNeural": [refused]})
    _say(tmp_path, "fr-FR-DeniseNeural")
    assert {c[:5] for c in calls} == {"fr-FR"}
