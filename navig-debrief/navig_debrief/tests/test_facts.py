"""Facts must be reconcilable with the transcript — that is the whole point."""

from __future__ import annotations

from pathlib import Path

import pytest

from navig_debrief.facts import (
    DebriefError,
    build_facts,
    find_session,
    session_index,
    session_title,
)
from navig_debrief.tests.conftest import write_session


def test_reads_multi_frame_transcript(dsh_root: Path, session_records: list) -> None:
    path = write_session(dsh_root, session_records)
    facts = build_facts(path)

    assert facts["session"]["title"] == "Test session"
    assert facts["session"]["model"] == "deepseek-flash"
    assert facts["stats"] == {
        "turns": 1,
        "toolCalls": 3,
        "failedCalls": 1,
        "files": 1,
        "commands": 1,
        "deliverables": 1,
        "images": 0,
        "roles": {"inspect": 1, "change": 2},
    }


def test_turn_summary_is_the_first_text(dsh_root: Path, session_records: list) -> None:
    facts = build_facts(write_session(dsh_root, session_records))
    assert facts["turns"][0]["summary"] == "Scanning the system."
    assert facts["turns"][0]["durationMs"] == 700


def test_files_and_results_are_joined_by_call_id(dsh_root: Path, session_records: list) -> None:
    facts = build_facts(write_session(dsh_root, session_records))
    files = facts["files"]
    assert len(files) == 1
    row = files[0]
    assert row["path"].replace("\\", "/").endswith("out/report.html")
    assert (row["writes"], row["edits"], row["ops"], row["failed"]) == (1, 1, 2, 1)


def test_commands_carry_role_and_status(dsh_root: Path, session_records: list) -> None:
    facts = build_facts(write_session(dsh_root, session_records))
    cmd = facts["commands"][0]
    assert cmd["role"] == "inspect"
    assert cmd["ok"] is True
    assert cmd["description"] == "List running services"


def test_deliverables_are_deduped(dsh_root: Path, session_records: list) -> None:
    facts = build_facts(write_session(dsh_root, session_records))
    assert len(facts["deliverables"]) == 1
    assert facts["deliverables"][0]["description"] == "report v2"


def test_todos_use_the_last_list(dsh_root: Path, session_records: list) -> None:
    facts = build_facts(write_session(dsh_root, session_records))
    assert [t["status"] for t in facts["todos"]] == ["completed", "pending"]


def test_find_session_by_id_and_latest(dsh_root: Path, session_records: list) -> None:
    write_session(dsh_root, session_records, session_id="session-aaaa-1")
    write_session(dsh_root, session_records, session_id="session-bbbb-2", workspace="--D-Other--")

    assert find_session("bbbb").id == "session-bbbb-2"
    assert find_session("last").id in {"session-aaaa-1", "session-bbbb-2"}
    with pytest.raises(DebriefError):
        find_session("does-not-exist")


def test_missing_sessions_is_a_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "empty"))
    with pytest.raises(DebriefError, match="no DSH sessions"):
        find_session(None)


def test_index_and_title(dsh_root: Path, session_records: list) -> None:
    path = write_session(dsh_root, session_records)
    rows = session_index(limit=5, titles=True)
    assert rows and rows[0]["id"] == "session-test-0001"
    assert rows[0]["title"] == "Test session"
    assert session_title(path) == "Test session"


def test_torn_line_is_ignored(dsh_root: Path, session_records: list) -> None:
    path = write_session(dsh_root, session_records)
    with path.open("ab") as fh:
        fh.write(b"\x28\xb5\x2f\xfd")  # a bare zstd magic with no frame behind it
    facts = build_facts(path)
    assert facts["stats"]["toolCalls"] == 3
