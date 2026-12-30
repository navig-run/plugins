"""`navig obs publish` — clips parked on the brain, one Telegram card each."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from navig_obs.commands import publish as pub
from navig_obs.commands.obs import obs_app

runner = CliRunner()
CHAT = "-1001234567890"


class Resp:
    def __init__(self, status: int, body: dict[str, Any]):
        self.status_code = status
        self._body = body

    def json(self) -> dict[str, Any]:
        return self._body


class Brain:
    """The gateway's Studio routes, in memory."""

    def __init__(self) -> None:
        self.posts: dict[int, dict[str, Any]] = {}
        self.uploads: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.scripts: list[str] = []
        self.card_rc = 0

    def gw(self, method: str, path: str, **kw: Any) -> Resp:
        self.calls.append((method, path))
        if method == "GET" and path == "/api/deck/studio/posts":
            cid = (kw.get("params") or {}).get("content_id")
            return Resp(200, {"ok": True, "data": {
                "posts": [p for p in self.posts.values() if p["content_id"] == cid]}})
        if method == "POST" and path == "/api/deck/studio/media":
            name = kw["files"]["file"][0]
            self.uploads.append(name)
            return Resp(200, {"ok": True, "data": {"path": f"/brain/media/{len(self.uploads)}.mp4"}})
        if method == "POST" and path == "/api/deck/studio/posts":
            body = kw["json"]
            pid = len(self.posts) + 1
            self.posts[pid] = {"id": pid, "content_id": body["external"]["content_id"], "body": body,
                               "approval_state": "pending", "status": body["status"],
                               "content_hash": f"sha256:{pid:064d}", "content": body["content"]}
            return Resp(201, {"ok": True, "data": {"post_id": pid, "acceptance": "created",
                                                   "version": {"content_hash": f"sha256:{pid:064d}"}}})
        raise AssertionError(f"unexpected call {method} {path}")

    def run(self, script: str, host: str | None) -> tuple[int, str]:
        self.scripts.append(script)
        if self.card_rc:
            return self.card_rc, "telegram refused"
        return 0, json.dumps({"card_id": f"c{len(self.scripts)}", "message_id": 7, "media": "video"})


@pytest.fixture
def brain(monkeypatch, tmp_path):
    b = Brain()
    monkeypatch.setattr(pub, "_gw", b.gw)
    monkeypatch.setattr(pub, "_run_remote", b.run)
    monkeypatch.setattr(pub, "_recording_active", lambda: False)
    monkeypatch.setattr(pub, "_cfg", lambda key: None)
    return b


@pytest.fixture
def session(monkeypatch, tmp_path):
    """A recorded session whose two clips are already cut."""
    sdir = tmp_path / "20261217-100000-abcd"
    sdir.mkdir()
    (sdir / "session.json").write_text(json.dumps({"sessionId": sdir.name, "endEpoch": None}),
                                       encoding="utf-8")
    out = sdir / "clips"
    out.mkdir()
    files = []
    for i in (1, 2):
        f = out / f"clip-{i}.mp4"
        f.write_bytes(b"\x00" * 64)
        files.append(f)
    results = [
        {"file": str(files[0]), "t0": 8.5, "t1": 21.5, "kinds": ["hacker"],
         "captions": [{"t0": 1.0, "t1": 3.0, "text": "Access granted. To me."}]},
        {"file": str(files[1]), "t0": 98.5, "t1": 104.5, "kinds": ["celebrate"], "captions": []},
    ]

    def fake_build(sdir_, **kw):
        plan = [] if kw.get("dry_run") else None
        if kw.get("dry_run"):
            class C:
                def __init__(self, r): self.r = r
                def to_json(self): return {k: v for k, v in self.r.items() if k != "file"}
            plan = [C(r) for r in results]
        return {"record": {"sessionId": sdir.name}, "plan": plan or [], "rec": None, "markers": [],
                "lines": [], "results": None if kw.get("dry_run") else results,
                "out_dir": None if kw.get("dry_run") else out}

    monkeypatch.setattr(pub, "build_clips", fake_build)
    return sdir


def _run(*args: str):
    return runner.invoke(obs_app, ["publish", *args])


def test_needs_a_destination(brain, session):
    res = _run("--session", str(session))
    assert res.exit_code == 2 and "--to telegram:" in res.output
    assert brain.calls == [] and brain.scripts == []


def test_refuses_a_destination_that_is_not_a_chat(brain, session):
    res = _run("--session", str(session), "--to", "x:@someone")
    assert res.exit_code == 2


def test_parks_each_clip_and_sends_its_card(brain, session):
    res = _run("--session", str(session), "--to", f"telegram:{CHAT}", "--json")
    assert res.exit_code == 0, res.output
    assert brain.uploads == ["clip-1.mp4", "clip-2.mp4"]
    assert len(brain.posts) == 2 and len(brain.scripts) == 2
    first = brain.posts[1]["body"]
    # parked: approval required, expires, goes only where it was told
    assert first["external"]["approval_policy"] == "required"
    assert first["status"] == "scheduled" and first["expires_at"] > first["run_at"]
    assert first["targets"] == [{"network": "telegram", "target": CHAT}]
    assert first["content"]["media"][0] == {"path": "/brain/media/1.mp4", "kind": "video",
                                            "filename": "clip-1.mp4"}
    assert first["body"] == "Access granted. To me."  # what he says in the clip
    assert brain.posts[2]["body"]["body"] == "celebrate"  # nothing said → what happens
    cid = first["external"]["content_id"]
    assert cid.endswith(f":{session.name}:01")
    # the card is bound to that exact post and version, created on the brain
    s = brain.scripts[0]
    assert "social card" in s and "--post-id 1" in s and f"sha256:{1:064d}" in s
    assert "--video /brain/media/1.mp4" in s and cid in s
    assert '"social", "track"' in s and '"social", "reject", "1"' in s
    data = json.loads(res.output)
    assert [r["state"] for r in data["clips"]] == ["awaiting your tap"] * 2
    # the session is closed, and the run is recorded beside the clips
    assert json.loads((session / "session.json").read_text())["endEpoch"] is not None
    assert (session / "clips" / pub.PUBLISHED_FILE).is_file()


def test_rerun_parks_nothing_twice(brain, session):
    assert _run("--session", str(session), "--to", CHAT).exit_code == 0
    before = (len(brain.uploads), len(brain.posts), len(brain.scripts))
    res = _run("--session", str(session), "--to", CHAT, "--json")
    assert res.exit_code == 0, res.output
    assert (len(brain.uploads), len(brain.posts), len(brain.scripts)) == before
    assert {r["state"] for r in json.loads(res.output)["clips"]} == {"exists"}


def test_dry_run_uploads_and_cards_nothing(brain, session):
    res = _run("--session", str(session), "--to", CHAT, "--dry-run", "--json")
    assert res.exit_code == 0, res.output
    assert brain.uploads == [] and brain.posts == {} and brain.scripts == []
    assert all(m == "GET" for m, _ in brain.calls)
    assert [r["state"] for r in json.loads(res.output)["clips"]] == ["would park"] * 2
    assert json.loads((session / "session.json").read_text())["endEpoch"] is None


def test_a_failed_card_leaves_the_post_parked_and_resend_recovers(brain, session):
    brain.card_rc = 1
    res = _run("--session", str(session), "--to", CHAT)
    assert res.exit_code == 1 and "--resend-card" in res.output
    assert len(brain.posts) == 2  # parked, expiring on their own — never posted
    brain.card_rc = 0
    res = _run("--session", str(session), "--to", CHAT, "--resend-card", "--json")
    assert res.exit_code == 0, res.output
    assert len(brain.posts) == 2 and len(brain.uploads) == 2  # nothing created again
    assert [r["state"] for r in json.loads(res.output)["clips"]] == ["card re-sent"] * 2
    assert "--video /brain/media/1.mp4" in brain.scripts[-2]


def test_refuses_while_obs_is_recording(brain, session, monkeypatch):
    monkeypatch.setattr(pub, "_recording_active", lambda: True)
    res = _run("--session", str(session), "--to", CHAT)
    assert res.exit_code == 1 and "still recording" in res.output
    assert brain.calls == []


def test_card_script_quotes_what_it_shows():
    s = pub.card_script(title="x clip · hacker", brain_path="/b/it's.mp4", caption='a "b" $(rm -rf /)',
                        post_id=3, content_hash="sha256:ab", content_id="x:s:01", ttl_hours=26)
    assert "'a \"b\" $(rm -rf /)'" in s  # shell-quoted, never evaluated
    assert "--post-id 3" in s and "--ttl-hours 26" in s


@pytest.mark.parametrize("raw,ok", [("telegram:-100123", True), ("-100123", True), ("123", True),
                                    ("telegram:@chan", False), ("x:-100", False), ("", False)])
def test_parse_target(raw, ok):
    if ok:
        assert pub.parse_target(raw)[0] == "telegram"
    else:
        with pytest.raises(ValueError):
            pub.parse_target(raw)


def test_caption_is_capped_for_telegram():
    clip = {"captions": [{"text": "x" * 5000}], "kinds": []}
    assert len(pub.caption_for(clip)) == pub.CAPTION_MAX


def _profile_with_captions(tmp_path, monkeypatch, captions: Any) -> None:
    from navig_obs.show import profile as profile_mod

    f = tmp_path / "show.json"
    f.write_text(json.dumps({"profileVersion": 1, "name": "T",
                             "character": {"momentKinds": ["celebrate", "lag"],
                                           "clipCaptions": captions}}), encoding="utf-8")
    monkeypatch.setenv(profile_mod.ENV, str(f))


def test_a_silent_clip_takes_the_profile_line_in_the_stage_language(tmp_path, monkeypatch):
    _profile_with_captions(tmp_path, monkeypatch, {
        "celebrate": {"en": "He did it.", "fr": "Il l'a fait."},
        "lag": {"en": "Slow down."},
    })
    silent = {"captions": [], "kinds": ["celebrate"]}
    assert pub.caption_for(silent, "fr") == "Il l'a fait."
    assert pub.caption_for(silent, "ru") == "He did it."  # no Russian line → English
    assert pub.caption_for({"captions": [], "kinds": ["dance", "lag"]}, "fr") == "Slow down."
    assert pub.caption_for({"captions": [], "kinds": ["dance"]}, "en") == "dance"
    spoken = {"captions": [{"text": "Access granted."}], "kinds": ["celebrate"]}
    assert pub.caption_for(spoken, "fr") == "Access granted."  # what was said always wins


def test_a_profile_caption_that_is_not_per_language_is_refused(tmp_path):
    from navig_obs.show import profile as profile_mod

    with pytest.raises(profile_mod.ProfileError):
        profile_mod.validate({"profileVersion": 1, "character": {"clipCaptions": {"celebrate": "x"}}})


def test_publish_parks_the_silent_clip_with_the_stage_language_line(brain, session, tmp_path, monkeypatch):
    _profile_with_captions(tmp_path, monkeypatch, {"celebrate": {"en": "He did it.", "ru": "Он смог."}})
    cut = pub.build_clips

    def russian_stage(sdir_, **kw):
        b = cut(sdir_, **kw)
        return {**b, "record": {**b["record"], "lang": "ru"}}

    monkeypatch.setattr(pub, "build_clips", russian_stage)
    res = _run("--session", str(session), "--to", f"telegram:{CHAT}", "--json")
    assert res.exit_code == 0, res.output
    assert brain.posts[1]["body"]["body"] == "Access granted. To me."  # spoken: unchanged
    assert brain.posts[2]["body"]["body"] == "Он смог."
    assert "Он смог." in brain.scripts[1]  # the card shows exactly what the post will say


def test_clips_command_still_plans_through_the_shared_helpers(monkeypatch, tmp_path):
    """`navig obs clips` and `publish` share build_clips; clips' own contract holds."""
    from navig_obs.show import moments

    monkeypatch.setenv("NAVIG_OBS_SESSIONS", str(tmp_path))
    r = moments.Recorder(root=tmp_path)
    import time
    now = int(time.time() * 1000)
    r.record({"kind": "hacker", "lang": "en"}, {"outputActive": True, "outputDuration": 20_000},
             {"scene": "s", "collection": "c (en)"}, now)
    res = runner.invoke(obs_app, ["clips", "--dry-run", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["clips"][0]["kinds"] == ["hacker"]
    assert Path(json.loads(res.output)["session"]).is_dir()


def test_the_brain_script_travels_raw_on_stdin(monkeypatch):
    """`navig run --b64 <already encoded>` relies on navig guessing it is base64 — a
    card script once ran as literal base64 text on the brain (exit 127). The raw
    script must go in on stdin so navig encodes it exactly once."""
    seen = {}

    class Done:
        returncode = 0
        stdout = 'Read 9 bytes from stdin\n{"returncode": 0, "stdout": "{\\"card_id\\": \\"c1\\"}", "stderr": ""}'
        stderr = ""

    def fake_run(argv, **kw):
        seen["argv"], seen["input"], seen["env"] = argv, kw.get("input"), kw.get("env") or {}
        return Done()

    monkeypatch.setattr(pub.subprocess, "run", fake_run)
    rc, out = pub._run_remote("echo hi\n", "outpost")
    assert seen["argv"] == ["navig", "run", "--json", "--b64", "--stdin"]
    assert seen["input"] == "echo hi\n" and seen["env"]["NAVIG_ACTIVE_HOST"] == "outpost"
    assert rc == 0 and json.loads(out)["card_id"] == "c1"
