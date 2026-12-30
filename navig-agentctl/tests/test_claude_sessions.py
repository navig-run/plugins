"""Session discovery: JSONL parsing, titles, states and the live process join."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

from navig_agentctl import claude_sessions


def _write_session(root: Path, sid: str, lines: list[dict], *, age_minutes: float = 0.0) -> Path:
    project = root / "proj"
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{sid}.jsonl"
    with open(path, "w", encoding="utf-8") as fh:
        for line in lines:
            fh.write(json.dumps(line) + "\n")
    if age_minutes:
        stamp = time.time() - age_minutes * 60
        os.utime(path, (stamp, stamp))
    return path


def _user(sid: str, text: str, cwd: str = "E:/projects/apps/navig") -> dict:
    return {
        "type": "user",
        "sessionId": sid,
        "cwd": cwd,
        "gitBranch": "main",
        "message": {"role": "user", "content": text},
    }


def _assistant(sid: str, text: str = "", tool: bool = False, cwd: str = "E:/projects/apps/navig") -> dict:
    content = []
    if text:
        content.append({"type": "text", "text": text})
    if tool:
        content.append({"type": "tool_use", "name": "Bash", "input": {}})
    return {
        "type": "assistant",
        "sessionId": sid,
        "cwd": cwd,
        "gitBranch": "main",
        "message": {"role": "assistant", "content": content},
    }


def test_scan_reads_title_state_and_closeout_hint(tmp_path: Path, monkeypatch):
    sid_done = "aaaaaaaa-1111-4111-8111-111111111111"
    sid_open = "bbbbbbbb-2222-4222-8222-222222222222"
    _write_session(
        tmp_path,
        sid_done,
        [
            {"type": "custom-title", "sessionId": sid_done, "customTitle": "Navig Lens toolkits"},
            _user(sid_done, "finish this"),
            _assistant(sid_done, "Final answer: landed on main and verified."),
        ],
        age_minutes=10,
    )
    _write_session(tmp_path, sid_open, [_user(sid_open, "still going?")], age_minutes=30)
    monkeypatch.setenv("NAVIG_CLAUDE_PROJECTS_DIR", str(tmp_path))

    records = claude_sessions.scan_sessions(project="proj")
    assert [r.session_id for r in records][0] == sid_done  # newest first
    done = next(r for r in records if r.session_id == sid_done)
    assert done.title == "Navig Lens toolkits"
    assert done.state == "waiting"
    assert done.done_hint is True
    assert done.cwd == "E:/projects/apps/navig"
    assert done.first_prompt.startswith("finish this")
    assert done.git_branch == "main"
    open_ = next(r for r in records if r.session_id == sid_open)
    assert open_.state == "awaiting-tool-result"
    assert open_.done_hint is False


def test_tool_use_without_text_is_still_a_waiting_turn(tmp_path: Path, monkeypatch):
    sid = "cccccccc-3333-4333-8333-333333333333"
    _write_session(tmp_path, sid, [_assistant(sid, tool=True)])
    monkeypatch.setenv("NAVIG_CLAUDE_PROJECTS_DIR", str(tmp_path))
    record = claude_sessions.scan_sessions(project="proj")[0]
    assert record.state == "waiting"
    assert record.last_text == ""


def test_find_session_validates_the_id_shape(tmp_path: Path, monkeypatch):
    sid = "dddddddd-4444-4444-8444-444444444444"
    _write_session(tmp_path, sid, [_assistant(sid, "done")])
    monkeypatch.setenv("NAVIG_CLAUDE_PROJECTS_DIR", str(tmp_path))
    assert claude_sessions.find_session(sid, project="proj").session_id == sid
    assert claude_sessions.find_session("../../etc/passwd", project="proj") is None


def test_match_title_is_exact_then_unique_prefix(tmp_path: Path, monkeypatch):
    sid_a = "eeeeeeee-5555-4555-8555-555555555555"
    sid_b = "ffffffff-6666-4666-8666-666666666666"
    _write_session(tmp_path, sid_a, [{"type": "custom-title", "customTitle": "Navig Lens toolkits"}])
    _write_session(tmp_path, sid_b, [{"type": "custom-title", "customTitle": "Navig Memory Engine"}])
    monkeypatch.setenv("NAVIG_CLAUDE_PROJECTS_DIR", str(tmp_path))
    records = claude_sessions.scan_sessions(project="proj")
    assert claude_sessions.match_title(records, "Navig Lens toolkits").session_id == sid_a
    assert claude_sessions.match_title(records, "navig lens toolkits") is not None
    assert claude_sessions.match_title(records, "Unrelated title at all") is None


def test_live_agents_parses_json_and_fails_open(monkeypatch):
    payload = json.dumps(
        [
            {"sessionId": "sid-1", "pid": 42, "status": "busy", "kind": "interactive", "cwd": "E:/x"},
            {"sessionId": "", "pid": 7, "status": "idle"},
        ]
    )
    monkeypatch.setattr(
        claude_sessions.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=payload, stderr=""),
    )
    agents = claude_sessions.live_agents()
    assert set(agents) == {"sid-1"}
    assert agents["sid-1"]["status"] == "busy"

    monkeypatch.setattr(
        claude_sessions.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="broken"),
    )
    assert claude_sessions.live_agents() == {}


def test_merge_live_lets_a_busy_process_win(tmp_path: Path, monkeypatch):
    sid = "99999999-7777-4777-8777-777777777777"
    _write_session(tmp_path, sid, [_assistant(sid, "report")])
    monkeypatch.setenv("NAVIG_CLAUDE_PROJECTS_DIR", str(tmp_path))
    record = claude_sessions.scan_sessions(project="proj")[0]
    merged = claude_sessions.merge_live([record], {sid: {"status": "busy", "pid": 5}})
    assert merged[0].state == "working"
    assert merged[0].live == "busy"
    assert merged[0].pid == 5


def test_session_close_marker_is_detected(tmp_path: Path, monkeypatch):
    sid = "abcdefab-9999-4999-8999-999999999999"
    _write_session(
        tmp_path,
        sid,
        [_assistant(sid, "Done: gate green.\nSESSION CLOSED")],
    )
    monkeypatch.setenv("NAVIG_CLAUDE_PROJECTS_DIR", str(tmp_path))
    record = claude_sessions.scan_sessions(project="proj")[0]
    assert record.closed is True


def test_session_without_close_marker_is_not_closed(tmp_path: Path, monkeypatch):
    sid = "fedcbafe-8888-4888-8888-888888888888"
    _write_session(tmp_path, sid, [_assistant(sid, "Final answer: done.")])
    monkeypatch.setenv("NAVIG_CLAUDE_PROJECTS_DIR", str(tmp_path))
    record = claude_sessions.scan_sessions(project="proj")[0]
    assert record.closed is False
