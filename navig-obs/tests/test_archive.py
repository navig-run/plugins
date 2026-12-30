"""`navig obs session archive`: verified copy, contract untouched, clips planned from markers."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_obs import archive as ar
from navig_obs.commands.obs import obs_app

runner = CliRunner()


def _session(tmp_path, *, closed=True, markers=None, rec_bytes=b"\x00rec" * 1000):
    sdir = tmp_path / "sessions" / "s1"
    sdir.mkdir(parents=True)
    rec = tmp_path / "Videos" / "2026-10-16 10-00-00.mkv"
    rec.parent.mkdir(parents=True)
    rec.write_bytes(rec_bytes)
    record = {
        "contractVersion": 1, "sessionId": "s1", "startEpoch": 1_000_000,
        "endEpoch": 1_000_000 + 120_000 if closed else None, "scene": "02 The Architect",
        "collection": "SCHEMA BROADCAST (en)", "lang": "en", "portrait": False,
        "recordingPath": str(rec), "markersFile": "markers.jsonl", "showId": None,
    }
    (sdir / "session.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    lines = markers if markers is not None else [
        {"contractVersion": 1, "tOffset": 3.0, "wallClock": "x", "label": "Pigeon cue", "kind": "cue"},
        {"contractVersion": 1, "tOffset": 60.0, "wallClock": "x", "label": "Big laugh", "kind": "bookmark"},
        {"contractVersion": 1, "tOffset": 118.0, "wallClock": "x", "label": "Outro", "kind": "scene"},
    ]
    (sdir / "markers.jsonl").write_text(
        "\n".join(json.dumps(m) for m in lines) + "\nnot json\n", encoding="utf-8")
    dest = tmp_path / "archive"
    dest.mkdir()
    return sdir, rec, dest


def test_archive_copies_verifies_and_keeps_the_contract_byte_identical(tmp_path):
    sdir, rec, dest = _session(tmp_path)
    before = (sdir / "session.json").read_bytes()
    out = ar.archive(sdir, dest)
    d = dest / "s1"
    assert (d / rec.name).read_bytes() == rec.read_bytes()
    assert out["sha256"] == ar.sha256(rec) and out["markers"] == 3
    assert (sdir / "session.json").read_bytes() == before  # contract 7 never gains fields
    assert (d / "session.json").read_bytes() == before
    stamp = json.loads((d / "archive.json").read_text())
    assert stamp["recordingSha256"] == out["sha256"] and (sdir / "archive.json").is_file()
    assert rec.is_file()  # nothing local is deleted


def test_edl_windows_are_clamped_to_the_recording(tmp_path):
    sdir, rec, dest = _session(tmp_path)
    out = ar.archive(sdir, dest, pre=8, post=20)
    edl = json.loads((dest / "s1" / "edl.json").read_text())
    assert edl["sources"] == [{"id": "rec", "path": rec.name}]
    segs = [o["segments"][0] for o in edl["outputs"]]
    assert segs[0] == {"src": "rec", "t0": 0.0, "t1": 23.0}  # pre clamped at 0
    assert segs[2] == {"src": "rec", "t0": 110.0, "t1": 120.0}  # post clamped at the end
    assert out["clips"] == 3
    assert edl["outputs"][1]["file"] == "clips/02-bookmark-big-laugh.mp4"


def test_kind_filter(tmp_path):
    sdir, _, dest = _session(tmp_path)
    assert ar.archive(sdir, dest, kinds={"cue"})["clips"] == 1


def test_rerun_is_a_noop_and_a_bad_copy_is_never_kept(tmp_path, monkeypatch):
    sdir, rec, dest = _session(tmp_path)
    ar.archive(sdir, dest)
    copied = dest / "s1" / rec.name
    mtime = copied.stat().st_mtime_ns
    ar.archive(sdir, dest)
    assert copied.stat().st_mtime_ns == mtime  # verified copy left alone

    sdir2, rec2, dest2 = _session(tmp_path / "b")
    real = ar.sha256
    calls = {"n": 0}

    def flaky(path):
        calls["n"] += 1
        return "corrupt" if path.name.endswith(".part") else real(path)

    monkeypatch.setattr(ar, "sha256", flaky)
    with pytest.raises(OSError, match="does not match"):
        ar.archive(sdir2, dest2)
    assert not list((dest2 / "s1").glob("*.part")) and not (dest2 / "s1" / rec2.name).exists()


def test_rerun_on_a_full_share_succeeds_when_the_copy_is_already_verified(tmp_path, monkeypatch):
    sdir, rec, dest = _session(tmp_path)
    ar.archive(sdir, dest)
    full = type("Usage", (), {"free": 10})()
    monkeypatch.setattr(ar.shutil, "disk_usage", lambda _p: full)
    ar.archive(sdir, dest)  # nothing left to write, so the free-space gate must not refuse
    sdir2, _, dest2 = _session(tmp_path / "b")
    with pytest.raises(ar.ArchiveError, match="not enough room"):
        ar.archive(sdir2, dest2)


def test_refuses_open_session_missing_recording_and_missing_dest(tmp_path):
    sdir, rec, dest = _session(tmp_path, closed=False)
    with pytest.raises(ar.ArchiveError, match="still open"):
        ar.archive(sdir, dest)
    sdir2, rec2, dest2 = _session(tmp_path / "b")
    rec2.unlink()
    with pytest.raises(ar.ArchiveError, match="recording file not found"):
        ar.archive(sdir2, dest2)
    sdir3, _, _ = _session(tmp_path / "c")
    with pytest.raises(ar.ArchiveError, match="does not exist"):
        ar.archive(sdir3, tmp_path / "nowhere")


def test_cli_archive_and_usage_errors(tmp_path, monkeypatch):
    sdir, rec, dest = _session(tmp_path)
    monkeypatch.delenv("NAVIG_OBS_ARCHIVE", raising=False)
    monkeypatch.setattr("navig_obs.commands.session._archive_root", lambda to: None if not to else __import__("pathlib").Path(to))
    r = runner.invoke(obs_app, ["session", "archive", "--session", str(sdir)])
    assert r.exit_code == 2  # no destination
    r = runner.invoke(obs_app, ["session", "archive", "--session", str(sdir), "--to", str(dest), "--kind", "nope"])
    assert r.exit_code == 2
    r = runner.invoke(obs_app, ["session", "archive", "--session", str(sdir), "--to", str(dest), "--json"])
    assert r.exit_code == 0, r.output
    payload = json.loads(r.output)
    assert payload["clips"] == 3 and payload["cut"] is None


def test_clips_clamp_to_the_recordings_measured_length_not_the_session_clock(tmp_path, monkeypatch):
    # OBS markers use the recording's own clock; the session interval (120 s here)
    # is wall-clock and can be shorter than the media, which would drop a late marker.
    late = [{"contractVersion": 1, "tOffset": 125.0, "wallClock": "x", "label": "Encore", "kind": "cue"}]
    sdir, _, dest = _session(tmp_path, markers=late)
    monkeypatch.setattr(ar, "probe_seconds", lambda _p: 130.0)
    ar.archive(sdir, dest, pre=8, post=20)
    edl = json.loads((dest / "s1" / "edl.json").read_text())
    assert [o["segments"][0] for o in edl["outputs"]] == [{"src": "rec", "t0": 117.0, "t1": 130.0}]


def test_an_unmeasurable_recording_falls_back_to_the_session_interval():
    session = {"sessionId": "s", "startEpoch": 1_000, "endEpoch": 61_000}
    edl = ar.build_edl(session, [{"tOffset": 50.0}], recording_name="r.mkv", media_duration=None)
    assert edl["outputs"][0]["segments"][0]["t1"] == 60.0
