"""Fixtures: a synthetic DSH session with the record types the parser cares about."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import zstandard


def _frame(record: dict[str, Any]) -> bytes:
    return zstandard.ZstdCompressor().compress((json.dumps(record) + "\n").encode("utf-8"))


def write_session(
    root: Path,
    records: list[dict[str, Any]],
    *,
    session_id: str = "session-test-0001",
    workspace: str = "--C-Work--",
    cwd: str = "C:\\Work",
) -> Path:
    """Write a transcript where every record is its own zstd frame.

    That is exactly how DSH appends, and it is the part a one-shot decompressor
    gets wrong — so the fixture keeps the shape honest.
    """
    folder = root / "sessions" / workspace / session_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "session.v4.jsonl.zstd"
    head = {"type": "session", "version": 4, "id": session_id, "createdAt": 1000, "cwd": cwd}
    payload = b"".join([_frame({**head, "seq": 0})])
    for i, rec in enumerate(records, start=1):
        payload += _frame({"seq": i, **rec})
    path.write_bytes(payload)
    return path


@pytest.fixture()
def dsh_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "dsh"
    monkeypatch.setenv("DSH_HOME", str(root))
    return root


@pytest.fixture()
def session_records() -> list[dict[str, Any]]:
    return [
        {"type": "session/title", "time": 1100, "data": {"title": "Test session"}},
        {"type": "request/context", "time": 1100, "data": {"model": "deepseek-flash"}},
        {"type": "turn/start", "time": 1200, "data": {"turn": 1}},
        {
            "type": "assistant/message",
            "time": 1300,
            "data": {
                "turn": 1,
                "step": 1,
                "message": {"role": "assistant", "content": [{"type": "text", "text": "  Scanning   the system. "}]},
            },
        },
        {
            "type": "tool/call",
            "time": 1400,
            "data": {
                "turn": 1,
                "step": 1,
                "callId": "call-1",
                "name": "pwsh",
                "arguments": json.dumps({"command": "Get-Service | Where-Object Status -eq Running", "description": "List running services"}),
            },
        },
        {
            "type": "tool/result",
            "time": 1500,
            "data": {"toolCallId": "call-1", "isError": False, "message": {"content": [{"type": "text", "text": "ok"}]}},
        },
        {
            "type": "tool/call",
            "time": 1600,
            "data": {
                "turn": 1,
                "step": 1,
                "callId": "call-2",
                "name": "write",
                "arguments": json.dumps({"file_path": "C:\\Work\\out\\report.html", "content": "x"}),
            },
        },
        {
            "type": "tool/result",
            "time": 1700,
            "data": {"toolCallId": "call-2", "isError": True, "message": {"content": [{"type": "text", "text": "denied"}]}},
        },
        {
            "type": "tool/call",
            "time": 1750,
            "data": {"turn": 1, "step": 1, "callId": "call-3", "name": "edit", "arguments": json.dumps({"file_path": "C:\\Work\\out\\report.html"})},
        },
        {"type": "tool/result", "time": 1760, "data": {"toolCallId": "call-3", "isError": False, "message": {"content": []}}},
        {
            "type": "deliverables/presented",
            "time": 1800,
            "data": {"turn": 1, "files": [{"path": "C:\\Work\\out\\report.html", "description": "report"}]},
        },
        {
            "type": "deliverables/presented",
            "time": 1810,
            "data": {"turn": 1, "files": [{"path": "C:\\Work\\out\\report.html", "description": "report v2"}]},
        },
        {
            "type": "todo/write",
            "time": 1820,
            "data": {"todos": [{"content": "Scan services", "status": "completed"}, {"content": "Write report", "status": "pending"}]},
        },
        {"type": "turn/end", "time": 1900, "data": {"turn": 1}},
    ]
