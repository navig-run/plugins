"""Live captions: phrases cut right, words fixed, state honest, CLI and engine wired."""

from __future__ import annotations

import array
import json
import math
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from navig_obs.captions import engine as eng
from navig_obs.captions import segment as sg
from navig_obs.captions import state as st
from navig_obs.captions import text as tx
from navig_obs.commands.obs import obs_app

runner = CliRunner()
FRAME = sg.RATE * 30 // 1000


def tone(amplitude: int, frames: int) -> list[bytes]:
    out = []
    for f in range(frames):
        a = array.array("h", (int(amplitude * math.sin(2 * math.pi * 220 * (f * FRAME + i) / sg.RATE))
                              for i in range(FRAME)))
        out.append(a.tobytes())
    return out


def quiet(frames: int) -> list[bytes]:
    return [array.array("h", [0] * FRAME).tobytes() for _ in range(frames)]


def run(seg, frames):
    return [p for p in (seg.feed(f) for f in frames) if p]


# ── segmentation ─────────────────────────────────────────────────────────────
def test_a_spoken_phrase_ends_on_a_pause():
    phrases = run(sg.Segmenter(), quiet(20) + tone(6000, 50) + quiet(25))
    assert len(phrases) == 1
    # pre-roll + speech + the pause that closed it, in 30 ms frames
    assert len(phrases[0]) // (FRAME * 2) >= 50


def test_long_speech_is_cut_so_captions_keep_coming():
    phrases = run(sg.Segmenter(max_s=2.0), quiet(10) + tone(6000, 250) + quiet(25))
    assert len(phrases) >= 3


def test_a_click_is_not_a_phrase_and_silence_never_is():
    assert run(sg.Segmenter(), quiet(10) + tone(6000, 6) + quiet(40)) == []
    assert run(sg.Segmenter(), quiet(300)) == []


def test_the_gate_follows_the_room_noise():
    seg = sg.Segmenter()
    run(seg, tone(400, 200))  # a steady hum below the first gate
    assert seg.noise > 200
    assert run(seg, tone(400, 60) + quiet(25)) == []  # the hum alone never speaks


# ── words ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("raw", "fixed"),
    [
        ("Good evening, welcome to the Schema, we are live from the grid.",
         "Good evening, welcome to SCHEMA, we are live from the Grid."),
        ("welcome to SHIME", "Welcome to SCHEMA"),
        ("we are live from the Grille tonight", "We are live from the Grid tonight"),
        ("say it in the cat", "Say it in the chat"),
        ("Golub will read the news", "The pigeon will read the news"),
        ("we launch a mission lightning", "We launch a lightning mission"),
        ("a schematic of the network", "A schematic of the network"),
    ],
)
def test_names_are_fixed_and_nothing_else(raw, fixed):
    assert tx.fix(raw) == fixed


def test_silence_hallucinations_are_dropped_but_a_real_thank_you_is_not():
    assert tx.is_noise("Thank you.", no_speech_prob=0.7, avg_logprob=-0.4)
    assert tx.is_noise("Subtitles by the Amara.org community", no_speech_prob=0.5)
    assert not tx.is_noise("Thank you very much.", no_speech_prob=0.05, avg_logprob=-0.2)
    assert tx.is_noise("...")
    for filler in ("Hum", "Hmm.", "Uh...", "Euh", "um"):
        assert tx.is_noise(filler), filler
    assert not tx.is_noise("Humans of the Grid")
    assert not tx.is_noise("Welcome to the Grid.")


def test_a_long_line_keeps_its_newest_words():
    line = " ".join(f"word{i}" for i in range(60))
    out = tx.clip(line)
    assert out.endswith("word59") and len(out) <= tx.MAX_CHARS + 1 and out.startswith("…")


# ── state ────────────────────────────────────────────────────────────────────
def test_control_round_trips_and_rejects_unknown_languages(tmp_path):
    p = tmp_path / "c.json"
    st.Control(lang="ru", enabled=True).save(p)
    assert st.Control.load(p) == st.Control(lang="ru", enabled=True)
    p.write_text(json.dumps({"lang": "de", "enabled": True}), encoding="utf-8")
    assert st.Control.load(p).lang == "fr"


def test_a_stale_heartbeat_means_no_engine(tmp_path):
    p = tmp_path / "s.json"
    s = st.Status(state="listening", pid=123)
    s.save(p)
    assert st.Status.load(p).alive()
    assert not st.Status.load(p).alive(now=time.time() + st.STALE_S + 1)
    assert not st.Status(state="stopped", pid=1, heartbeat=time.time()).alive()


# ── which microphone ─────────────────────────────────────────────────────────
def test_the_mic_is_the_one_obs_opened_for_mic_aux(tmp_path):
    (tmp_path / "2026-10-16 10-00-00.txt").write_text(
        "WASAPI: Device 'Headset Microphone (2- A50 Mic)' [48000 Hz] initialized (source: Mic/Aux)\n"
        "WASAPI: Device 'Line (RODE AI-1)' [48000 Hz] initialized (source: Desktop Audio)\n",
        encoding="utf-8",
    )
    assert eng.resolve_mic(log_dir=tmp_path) == "Headset Microphone (2- A50 Mic)"
    assert eng.resolve_mic("My Mic", log_dir=tmp_path) == "My Mic"
    assert eng.resolve_mic(log_dir=tmp_path / "none") is None


def test_capture_reads_only_the_microphone():
    argv = eng.capture_cmd("Headset Microphone (2- A50 Mic)", None)
    assert argv[argv.index("-f") + 1] == "dshow"
    assert argv[argv.index("-i") + 1] == "audio=Headset Microphone (2- A50 Mic)"
    assert argv[-5:] == ["-ar", "16000", "-f", "s16le", "-"]
    assert argv.count("-i") == 1  # one input: the mic, nothing mixed in
    assert "-re" in eng.capture_cmd(None, __import__("pathlib").Path("x.wav"))


# ── the engine, end to end on a recording (fake model, real ffmpeg) ─────────
class FakeTranslator:
    def __init__(self, model, note):
        self.name, self.compute = model, "fake"

    def translate(self, pcm, lang):
        return f"{lang}:{len(pcm) // 32000}s"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_the_engine_captions_a_recording(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "state_dir", lambda: tmp_path)
    wav = tmp_path / "talk.wav"
    # 0.5 s quiet, 1.5 s "speech", 1 s quiet, 1.2 s "speech", 1 s quiet
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "aevalsrc='if(between(t,0.5,2)+between(t,3,4.2),0.4*sin(2*PI*220*t),0)':s=16000:d=5.2",
         str(wav)], check=True,
    )
    st.Control(lang="ru", enabled=True).save()
    sent: list[dict] = []
    e = eng.Engine(file=wav, emit=lambda d: sent.append(d) or True, translator_factory=FakeTranslator)
    assert e.run() == 0
    texts = [d["text"] for d in sent]
    # two phrases, each in the language the control file names (pre-roll +
    # speech + the closing pause make the first one ~2.3 s long)
    assert [t for t in texts if t] == ["ru:2s", "ru:1s"]
    assert texts[-1] == ""  # the screen is cleared when the engine stops
    status = st.Status.load()
    assert status.captions == 2 and status.state == "stopped"
    assert 0 < status.latency_median_s < 3


def test_a_missing_mic_is_an_honest_error(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(eng, "resolve_mic", lambda *_a, **_k: None)
    st.Control(lang="fr", enabled=True).save()
    e = eng.Engine(emit=lambda d: True, translator_factory=FakeTranslator)
    assert e.run() == 2
    s = st.Status.load()
    assert s.state == "error" and "microphone" in s.error


def test_a_model_that_cannot_load_is_an_honest_error(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(eng, "resolve_mic", lambda *_a, **_k: "Mic")
    st.Control(lang="fr", enabled=True).save()

    def broken(model, note):
        raise RuntimeError("CUDA out of memory")

    assert eng.Engine(emit=lambda d: True, translator_factory=broken).run() == 3
    assert "out of memory" in st.Status.load().error


# ── the CLI ──────────────────────────────────────────────────────────────────
@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "state_dir", lambda: tmp_path)
    cleared: list[int] = []
    monkeypatch.setattr("navig_obs.captions.control.clear_screen", lambda: cleared.append(1) or True)
    return SimpleNamespace(dir=tmp_path, cleared=cleared)


def test_on_starts_the_engine_and_reports_its_real_state(cli, monkeypatch):
    def fake_spawn():
        st.Status(state="listening", pid=4242, model="large-v3", compute="cuda int8_float16",
                  device="A50").save()
        return 4242

    monkeypatch.setattr("navig_obs.captions.control.spawn", fake_spawn)
    res = runner.invoke(obs_app, ["captions", "on", "ru", "--json"])
    assert res.exit_code == 0, res.output
    d = json.loads(res.output)
    assert d["control"] == {"lang": "ru", "enabled": True, "model": "large-v3", "device": None}
    assert d["status"]["alive"] and d["status"]["state"] == "listening"


def test_on_fails_loudly_when_the_engine_dies(cli, monkeypatch):
    def fake_spawn():
        st.Status(state="error", pid=7, error="no microphone").save()
        return 7

    monkeypatch.setattr("navig_obs.captions.control.spawn", fake_spawn)
    res = runner.invoke(obs_app, ["captions", "on", "fr"])
    assert res.exit_code != 0 and "did not start" in res.output


def test_lang_switches_without_a_restart(cli, monkeypatch):
    st.Status(state="listening", pid=1).save()
    monkeypatch.setattr("navig_obs.captions.control.spawn", lambda: pytest.fail("no restart"))
    res = runner.invoke(obs_app, ["captions", "lang", "ru", "--json"])
    assert res.exit_code == 0, res.output
    assert st.Control.load().lang == "ru"


def test_off_is_standard_mode_and_clears_the_screen(cli):
    st.Control(lang="fr", enabled=True).save()
    res = runner.invoke(obs_app, ["captions", "off", "--json"])
    assert res.exit_code == 0, res.output
    assert st.Control.load().enabled is False and cli.cleared == [1]


@pytest.mark.parametrize("cmd", [["on", "de"], ["lang", "en"]])
def test_only_french_and_russian_are_spoken_languages(cli, cmd):
    assert runner.invoke(obs_app, ["captions", *cmd]).exit_code == 2


# ── the OBS dock (gateway routes) ────────────────────────────────────────────
@pytest.fixture
def dock_app(monkeypatch):
    pytest.importorskip("aiohttp")
    from aiohttp import web

    from navig_obs import plugin
    from navig_obs.captions import control

    calls = []
    snap = {"control": {"lang": "fr", "enabled": True}, "status": {"alive": True, "state": "listening"}}
    monkeypatch.setattr(control, "snapshot", lambda: snap)
    monkeypatch.setattr(control, "turn_on", lambda lang: calls.append(("on", lang)) or snap)
    monkeypatch.setattr(control, "turn_off", lambda: calls.append(("off",)) or snap)
    monkeypatch.setattr("navig_obs.show.bridge._default_client",
                        lambda: SimpleNamespace(connect=lambda: None, close=lambda: None,
                                                request=lambda *a: {"outputActive": True}))
    app = web.Application()
    plugin._register_captions(app)
    return app, calls


def test_the_dock_reads_real_state_and_the_stream(dock_app):
    import asyncio

    async def body():
        from aiohttp.test_utils import TestClient, TestServer

        app, _ = dock_app
        async with TestClient(TestServer(app)) as c:
            d = await (await c.get("/api/deck/obs/captions")).json()
            assert d["status"]["state"] == "listening" and d["stream"] == {"live": True, "reconnecting": False}
            page = await (await c.get("/api/deck/obs/captions/dock")).text()
            assert "LIVE LANGUAGE" in page and "STANDARD" in page

    asyncio.run(body())

def test_the_dock_switches_language_from_its_own_page(dock_app):
    import asyncio

    async def body():
        from aiohttp.test_utils import TestClient, TestServer

        app, calls = dock_app
        async with TestClient(TestServer(app)) as c:
            origin = f"http://{c.server.host}:{c.server.port}"
            r = await c.post("/api/deck/obs/captions", json={"action": "on", "lang": "ru"}, headers={"Origin": origin})
            assert r.status == 200 and calls == [("on", "ru")]
            r = await c.post("/api/deck/obs/captions", json={"action": "off"})  # no Origin: a CLI/curl caller
            assert r.status == 200 and calls[-1] == ("off",)

    asyncio.run(body())

def test_another_website_cannot_drive_the_dock(dock_app):
    import asyncio

    async def body():
        from aiohttp.test_utils import TestClient, TestServer

        app, calls = dock_app
        async with TestClient(TestServer(app)) as c:
            r = await c.post("/api/deck/obs/captions", json={"action": "off"}, headers={"Origin": "https://evil.example"})
            assert r.status == 403 and calls == []  # refused before any move
            r = await c.post("/api/deck/obs/captions", json={"action": "format-disk"})
            assert r.status == 400
    asyncio.run(body())
