"""The conductor: lane sync, WIP-bounded dispatch, settle detection and review filing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from navig_agentctl import claude_sessions, conductor, lanes, review, vscode
from navig_agentctl.registry import AgentCtlStore

TITLES = {
    0: "Build the thing",
    1: "In flight",
    2: "Review me",
    3: "Some day",
}
SIDS = {
    0: "aaaaaaaa-1111-4111-8111-111111111111",
    1: "bbbbbbbb-2222-4222-8222-222222222222",
    2: "cccccccc-3333-4333-8333-333333333333",
    3: "dddddddd-4444-4444-8444-444444444444",
}


def layout(groups: dict[int, list[str]]) -> dict[str, Any]:
    tabs = []
    for group, titles in groups.items():
        for position, title in enumerate(titles):
            tabs.append({"title": title, "group": group, "active": position == 0})
    return {
        "groups": [{"index": group, "x": group * 600, "width": 600} for group in sorted(groups)],
        "tabs": tabs,
        "frames": [],
        "product": "vscode",
        "port": 9411,
        "pid": 1,
        "window_title": "test - Visual Studio Code",
    }


class FakeView:
    def __init__(self, session_ids: list[str] | None = None):
        self.session_ids = session_ids or []
        self.sent: list[str] = []
        self.working = False

    def wait_ready(self) -> bool:
        return True

    def read_session(self, known_ids: list[str]) -> dict[str, Any]:
        return {"reachable": True, "session_ids": self.session_ids}

    def read(self) -> dict[str, Any]:
        return {"reachable": True, "has_composer": True, "working": self.working}

    def send(self, text: str) -> dict[str, Any]:
        self.sent.append(text)
        return {"sent": True, "working": True, "composer_empty": True}

    def disconnect(self) -> None:
        return None


class FakeSidebar:
    def __init__(self, rows: list[dict[str, Any]]):
        self._rows = rows

    def sessions(self) -> list[dict[str, Any]]:
        return list(self._rows)


class FakeIDE:
    def __init__(
        self,
        layout_data: dict[str, Any],
        view: FakeView | None = None,
        sidebar_rows: list[dict[str, Any]] | None = None,
    ):
        self._layout = layout_data
        self.view = view or FakeView(list(SIDS.values()))
        self.sidebar_rows = (
            sidebar_rows
            if sidebar_rows is not None
            else [
                {"session_id": SIDS[index], "name": title, "status": "idle"}
                for index, title in TITLES.items()
            ]
        )
        self.activated: list[tuple[str, int]] = []
        self.moved: list[tuple[str, int, int]] = []
        self.cards: list[tuple[str, int]] = []

    def layout(self) -> dict[str, Any]:
        return self._layout

    def sidebar(self) -> FakeSidebar:
        return FakeSidebar(self.sidebar_rows)

    def activate_tab(self, title: str, group: int) -> dict[str, Any]:
        self.activated.append((title, group))
        return {"activated": title, "group": group}

    def move_tab(self, title: str, from_group: int, to_group: int, **kwargs) -> dict[str, Any]:
        self.moved.append((title, from_group, to_group))
        return {
            "moved": True,
            "method": "keybinding",
            "from_group": from_group,
            "to_group": to_group,
            "seconds": 0.5,
        }

    def open_card(self, path, group: int, **kwargs) -> dict[str, Any]:
        self.cards.append((str(path), group))
        return {"opened": True, "group": group, "preview": True}

    def visible_webview(self, group: int, timeout: float = 12.0) -> dict[str, Any]:
        return {"group": group}

    def claude_view(self, target: dict[str, Any]) -> FakeView:
        return self.view

    def webview_target(self, url_id: str) -> None:
        return None

    def disconnect(self) -> None:
        return None


def record(index: int, **overrides) -> claude_sessions.SessionRecord:
    values = {
        "session_id": SIDS[index],
        "title": TITLES[index],
        "cwd": "E:/projects/apps/navig",
        "git_branch": "main",
        "last_active": "2026-10-20T21:10:00",
        "state": "waiting",
        "closed": True,
        "last_text": (
            "Final answer: landed on main and verified.\n"
            "### Close-out\n"
            "**Landed** — the fix is on main\n"
            "Delivered:\n"
            "- fixed the bug\n"
            "Verified: fast gate green\n"
            "Remaining: none\n"
            "SESSION CLOSED"
        ),
        "live": "idle",
    }
    values.update(overrides)
    return claude_sessions.SessionRecord(**values)


@pytest.fixture
def patched(monkeypatch):
    state = {"records": [record(0), record(1), record(2), record(3)], "agents": {}}
    monkeypatch.setattr(claude_sessions, "scan_sessions", lambda **k: list(state["records"]))
    monkeypatch.setattr(claude_sessions, "live_agents", lambda: dict(state["agents"]))
    monkeypatch.setattr(claude_sessions, "find_session", lambda sid, **k: next(
        (r for r in state["records"] if r.session_id == sid), None
    ))
    monkeypatch.setattr(
        review,
        "git_evidence",
        lambda cwd, branch="": {
            "checked": True,
            "cwd": cwd,
            "repo_root": cwd,
            "worktree": cwd,
            "branch": branch or "main",
            "head_on_origin_main": True,
            "branch_exists": True,
            "dirty_count": 0,
            "dirty_sample": [],
            "origin_main": "x",
            "head": "y",
        },
    )
    return state


def test_sync_board_maps_editor_columns_to_lanes(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    ide = FakeIDE(
        layout(
            {
                0: [TITLES[0]],
                1: [TITLES[1]],
                2: [TITLES[2]],
                3: [TITLES[3]],
            }
        )
    )
    snapshot = conductor.sync_board(ide, store)
    by_title = {row["title"]: row for row in snapshot["items"]}
    assert by_title[TITLES[0]]["lane"] == "building"
    assert by_title[TITLES[1]]["lane"] == "in_process"
    assert by_title[TITLES[2]]["lane"] == "review"
    assert by_title[TITLES[3]]["lane"] == "later"


def test_sync_keeps_conductor_lifecycle_until_the_operator_moves_the_tab(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    ide = FakeIDE(layout({0: [TITLES[0]]}))
    conductor.sync_board(ide, store)
    key = lanes.item_key(title=TITLES[0])
    store.mark_dispatched(key, "2026-10-20T21:00:00.000000Z")
    # Same column: the lifecycle lane wins.
    conductor.sync_board(ide, store)
    assert store.lane(key)["lane"] == "in_process"
    # Operator drags the tab into the Review column: the operator wins.
    ide._layout = layout({0: [], 2: [TITLES[0]]})
    conductor.sync_board(ide, store)
    assert store.lane(key)["lane"] == "review"


def test_dispatch_dry_run_sends_nothing(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    extra = [
        {"session_id": "e" * 8 + "-1111-4111-8111-111111111111", "name": "Second build", "status": "idle"},
        {"session_id": "f" * 8 + "-2222-4222-8222-222222222222", "name": "Third build", "status": "idle"},
    ]
    ide = FakeIDE(layout({0: [TITLES[0], "Second build", "Third build"]}), sidebar_rows=extra + [{"session_id": SIDS[0], "name": TITLES[0], "status": "idle"}])
    report = conductor.dispatch(ide, store, dry_run=True)
    assert report["dry_run"] is True
    assert len(report["planned"]) == 3
    assert ide.activated == []  # a plan never touches the editor
    assert ide.view.sent == []
    assert all(row["lane"] == "building" for row in store.lanes())


def test_dispatch_obeys_wip_limit_and_marks_verified_sends(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    extra = [
        {"session_id": "e" * 8 + "-1111-4111-8111-111111111111", "name": "Second build", "status": "idle"},
        {"session_id": "f" * 8 + "-2222-4222-8222-222222222222", "name": "Third build", "status": "idle"},
    ]
    ide = FakeIDE(layout({0: [TITLES[0], "Second build", "Third build"]}), sidebar_rows=extra + [{"session_id": SIDS[0], "name": TITLES[0], "status": "idle"}])
    report = conductor.dispatch(ide, store, limit=2, dry_run=False, max_dispatches=2)
    assert len(report["dispatched"]) == 2
    assert ide.view.sent and "Build the thing" in ide.view.sent[0]
    assert conductor.CLOSE_MARKER in ide.view.sent[0]  # the close-out contract is in the prompt
    assert len(store.lanes("in_process")) == 2
    assert len(store.lanes("building")) == 1
    dispatched = [row for row in store.lanes("in_process")]
    assert all(row["dispatched_at"] for row in dispatched)
    # Lane transitions are physical: each dispatched tab was moved one column right.
    assert report["dispatched"][0]["tab_moved"]["moved"] is True
    assert [target for _, _, target in ide.moved][:2] == [1, 1]


def test_dispatch_skips_a_session_that_is_already_busy(tmp_path: Path, patched):
    patched["agents"] = {SIDS[0]: {"status": "busy", "pid": 5}}
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    ide = FakeIDE(layout({0: [TITLES[0]]}))
    report = conductor.dispatch(ide, store, limit=5, dry_run=False)
    assert report["dispatched"] == []
    assert report["skipped"][0]["reason"] == "SESSION_BUSY"
    assert store.lane(lanes.item_key(title=TITLES[0]))["lane"] == "building"


def test_dispatch_refuses_when_wip_is_full(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    patched["agents"] = {}
    for index in range(lanes.DEFAULT_WIP_LIMIT):
        sid = f"busy-{index:04d}"
        key = store.upsert_lane(
            {"title": f"flight {index}", "lane": "in_process", "session_id": sid}
        )
        store.mark_dispatched(key, "2026-10-20T21:00:00.000000Z")
        patched["agents"][sid] = {"status": "busy", "pid": 100 + index}
    # No sidebar rows: exercise the live-agent fallback that counts the busy sessions.
    ide = FakeIDE(layout({0: [TITLES[0]]}), sidebar_rows=[])
    report = conductor.dispatch(ide, store, limit=lanes.DEFAULT_WIP_LIMIT, dry_run=False)
    assert report["dispatched"] == []
    assert report["skipped"][0]["reason"] == "WIP_LIMIT"


def test_observe_settles_only_a_fresh_turn(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    ide = FakeIDE(layout({1: [TITLES[1]]}))
    key = store.upsert_lane(
        {"title": TITLES[1], "lane": "in_process", "session_id": SIDS[1]}
    )
    store.mark_dispatched(key, "2026-10-20T21:00:00.000000Z")
    # Stale turn: newer log write is required before settling.
    patched["records"][1].last_active = "2026-10-20T20:55:00"
    stale = conductor.observe(ide, store)
    assert stale["settled"] == []
    assert stale["waiting"][0]["reason"] == "NO_NEW_TURN"
    patched["records"][1].last_active = "2026-10-20T21:10:00"
    settled = conductor.observe(ide, store)
    assert settled["settled"][0]["session_id"] == SIDS[1]
    assert store.lane(key)["lane"] == "review"


def test_review_files_safe_cards_and_returns_pending_ones(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    key = store.upsert_lane(
        {"title": TITLES[1], "lane": "in_process", "session_id": SIDS[1], "group_index": 1}
    )
    store.mark_dispatched(key, "2026-10-20T21:00:00.000000Z")
    patched["records"][1].last_text = (
        "Final answer: shipped.\n"
        "### Close-out\n"
        "**Login guard** — shipped\n"
        "Delivered:\n"
        "- Guarded the login button against double clicks\n"
        "- Added the session refresh on the login screen\n"
        "Verified: fast gate green\n"
        "Remaining: none\n"
        "SESSION CLOSED"
    )
    ide = FakeIDE(layout({1: [TITLES[1]]}))
    verdict = conductor.review_items(store, item_ids=[key], ide=ide, move=True)[0]
    assert verdict["verdict"] == review.SAFE
    assert verdict["statement"].startswith("SESSION CAN BE CLOSED SAFELY")
    assert store.lane(key)["lane"] == "review"
    assert store.review_for(key)["verdict"] == review.SAFE
    # A safe verdict files the tab in the Review column, verified by the move call.
    assert ide.moved == [(TITLES[1], 1, 2)]
    # ... and writes a short magazine card (PNG rendered, Markdown twin), opened in Review.
    assert len(ide.cards) == 1
    card_path, card_group = ide.cards[0]
    assert card_group == 2
    assert card_path.endswith(".png")
    with open(card_path, "rb") as fh:
        assert fh.read(8) == b"\x89PNG\r\n\x1a\n"
    card_md = Path(verdict["card_files"]["markdown"]).read_text(encoding="utf-8")
    assert "SESSION CAN BE CLOSED SAFELY" in card_md
    assert "## In flight" in card_md  # headline
    assert "### Delivered" in card_md
    assert store.review_for(key)["evidence"]["summary"]["headline"] == TITLES[1]

    # A pending blocker sends the card back to In Process (still working), never building.
    pending_key = store.upsert_lane(
        {"title": TITLES[2], "lane": "in_process", "session_id": SIDS[2], "group_index": 1}
    )
    patched["records"][2].closed = False
    patched["records"][2].last_text = "Still going."
    pending = conductor.review_items(store, item_ids=[pending_key])[0]
    assert pending["verdict"] == review.BLOCKED
    assert review.is_pending(pending)
    # A session that stopped without SESSION CLOSED goes back to the idle queue for retry.\n    assert store.lane(pending_key)["lane"] == "building"\n    assert store.lane(pending_key)["dispatched_at"] == ""


def test_board_attaches_verdicts(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    key = store.upsert_lane({"title": TITLES[2], "lane": "review", "session_id": SIDS[2]})
    store.save_review(
        key,
        session_id=SIDS[2],
        verdict=review.SAFE,
        statement="SESSION CAN BE CLOSED SAFELY — ok",
        blockers=[],
        evidence={},
    )
    data = conductor.board(store)
    assert data["lanes"]["review"][0]["review"]["verdict"] == "safe_to_close"

def test_nudge_asks_a_pending_card_to_close_and_counts_attempts(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    key = store.upsert_lane(
        {"title": TITLES[1], "lane": "in_process", "session_id": SIDS[1], "group_index": 1}
    )
    store.mark_dispatched(key, "2026-10-20T21:00:00.000000Z")  # attempt 1
    store.save_review(
        key,
        session_id=SIDS[1],
        verdict="blocked",
        statement="SESSION CANNOT BE CLOSED SAFELY",
        blockers=["NO_CLOSE_MARKER"],
        evidence={},
    )
    patched["records"][1].closed = False
    patched["records"][1].last_text = "Still working; no marker yet."
    ide = FakeIDE(layout({1: [TITLES[1]]}))

    report = conductor.nudge(ide, store, max_attempts=2, dry_run=False)
    assert len(report["nudged"]) == 1
    assert report["nudged"][0]["attempt"] == 2
    assert conductor.NUDGE_PROMPT in ide.view.sent
    assert conductor.CLOSE_MARKER in conductor.NUDGE_PROMPT

    again = conductor.nudge(ide, store, max_attempts=2, dry_run=False)
    assert again["nudged"] == []
    assert again["skipped"][0]["reason"] == "MAX_ATTEMPTS"


def test_nudge_never_touches_a_card_with_real_leftovers(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    key = store.upsert_lane(
        {"title": TITLES[2], "lane": "in_process", "session_id": SIDS[2], "group_index": 1}
    )
    store.mark_dispatched(key, "2026-10-20T21:00:00.000000Z")
    store.save_review(
        key,
        session_id=SIDS[2],
        verdict="blocked",
        statement="SESSION CANNOT BE CLOSED SAFELY",
        blockers=["UNCOMMITTED_WORK"],
        evidence={},
    )
    ide = FakeIDE(layout({1: [TITLES[2]]}))
    report = conductor.nudge(ide, store, max_attempts=3, dry_run=False)
    assert report["nudged"] == []
    assert report["skipped"][0]["reason"] == "NOT_PENDING"

def test_organize_keeps_running_and_requeues_idle(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    running = store.upsert_lane(
        {"title": TITLES[0], "lane": "in_process", "session_id": SIDS[0], "group_index": 1}
    )
    idle = store.upsert_lane(
        {"title": TITLES[1], "lane": "in_process", "session_id": SIDS[1], "group_index": 1}
    )
    store.mark_dispatched(running, "2026-10-20T21:00:00.000000Z")
    store.mark_dispatched(idle, "2026-10-20T21:00:00.000000Z")
    patched["records"][1].closed = False
    sidebar = [
        {"session_id": SIDS[0], "name": TITLES[0], "status": "running"},
        {"session_id": SIDS[1], "name": TITLES[1], "status": "idle"},
    ]
    ide = FakeIDE(layout({1: [TITLES[0], TITLES[1]]}), sidebar_rows=sidebar)
    report = conductor.organize(ide, store, attempts_cap=3, dry_run=False)
    assert [row["item_id"] for row in report["kept"]] == [running]
    assert store.lane(running)["lane"] == "in_process"
    # The idle card goes back to the queue; its dispatch stamp is cleared, attempts kept.
    assert store.lane(idle)["lane"] == "building"
    assert store.lane(idle)["dispatched_at"] == ""
    assert store.attempts_for(idle) == 1


def test_organize_files_closed_sessions_and_explicit_dependencies(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    closed = store.upsert_lane(
        {"title": TITLES[0], "lane": "in_process", "session_id": SIDS[0], "group_index": 1}
    )
    waiting = store.upsert_lane(
        {"title": TITLES[1], "lane": "in_process", "session_id": SIDS[1], "group_index": 1}
    )
    store.mark_dispatched(closed, "2026-10-20T21:00:00.000000Z")
    store.mark_dispatched(waiting, "2026-10-20T21:00:00.000000Z")
    patched["records"][0].closed = True
    sidebar = [
        {"session_id": SIDS[0], "name": TITLES[0], "status": "idle"},
        {"session_id": SIDS[1], "name": TITLES[1], "status": "needs-input"},
    ]
    ide = FakeIDE(layout({1: [TITLES[0], TITLES[1]]}), sidebar_rows=sidebar)
    conductor.organize(ide, store, attempts_cap=3, dry_run=False)
    assert store.lane(closed)["lane"] == "review"
    assert store.lane(waiting)["lane"] == "review"
    review_row = store.review_for(waiting)
    assert review_row is not None and "NEEDS_INPUT" in review_row["blockers"]


def test_organize_promotes_running_building_cards_without_prompting(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    key = store.upsert_lane(
        {"title": TITLES[2], "lane": "building", "session_id": SIDS[2], "group_index": 0}
    )
    sidebar = [{"session_id": SIDS[2], "name": TITLES[2], "status": "running"}]
    ide = FakeIDE(layout({0: [TITLES[2]]}), sidebar_rows=sidebar)
    report = conductor.organize(ide, store, attempts_cap=3, dry_run=False)
    assert store.lane(key)["lane"] == "in_process"
    assert report["promoted"]
    assert ide.view.sent == []  # organization never prompts

def test_sync_board_keeps_cards_for_live_sessions_whose_tab_is_not_rendered(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    key = store.upsert_lane(
        {"title": "Scrolled out session", "lane": "building", "session_id": SIDS[1]}
    )
    sidebar = [{"session_id": SIDS[1], "name": "Scrolled out session", "status": "idle"}]
    # The layout does not render that tab at all (overflowed strip).
    ide = FakeIDE(layout({0: [TITLES[0]]}), sidebar_rows=sidebar)
    conductor.sync_board(ide, store)
    assert store.lane(key) is not None


def test_organize_survives_a_failed_tab_move(tmp_path: Path, patched):
    store = AgentCtlStore(db_path=tmp_path / "b.db")
    key = store.upsert_lane(
        {"title": TITLES[2], "lane": "in_process", "session_id": SIDS[2], "group_index": 1}
    )
    store.mark_dispatched(key, "2026-10-20T21:00:00.000000Z")
    patched["records"][2].closed = False
    patched["records"][2].last_text = "still working"

    class FailingMoveIDE(FakeIDE):
        def move_tab(self, title, from_group, to_group, **kwargs):
            raise vscode.VSCodeError("MOVE_FAILED", "keybinding unavailable")

    sidebar = [{"session_id": SIDS[2], "name": TITLES[2], "status": "idle"}]
    ide = FailingMoveIDE(layout({1: [TITLES[2]]}), sidebar_rows=sidebar)
    report = conductor.organize(ide, store, attempts_cap=3, dry_run=False)
    # The ledger still records the intent, and the move failure is reported, not raised.
    assert store.lane(key)["lane"] == "building"
    assert report["requeued"][0]["move"]["reason"] == "MOVE_FAILED"
