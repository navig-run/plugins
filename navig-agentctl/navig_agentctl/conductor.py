"""The conductor — moves sessions through the four lanes and drains the Building column.

This is NAVIG's Agent Control Center *Orchestrator* phase, scoped to the operator's real
workflow: four VS Code editor columns, left to right = Building → In Process → Review →
Later. The conductor:

1. **syncs** the board from the editor's own columns (never by port, never by guess);
2. **dispatches** up to the WIP budget into the Building lane by activating each tab and
   typing a finish instruction into *that session's own chat* — the session continues in
   place, no fork, no copy, no relaunch;
3. **observes** until the turn settles (``claude agents --json`` idle AND a turn written
   after dispatch) — a dispatched message is never treated as done;
4. **reviews** each settled session through :mod:`navig_agentctl.review`, which is the only
   component allowed to emit ``SESSION CAN BE CLOSED SAFELY``.

Hard safety rules, enforced here and by the transport:

* only rows in the Building lane are ever dispatched;
* never more than ``limit`` sessions in flight (default 5, the operator's WIP budget);
* a session already working is skipped, never queued behind itself;
* nothing is closed: activating a tab and typing is the whole mutation.
"""

from __future__ import annotations

import re
import time
from typing import Any

from navig.store.base import utcnow
from navig_agentctl import claude_sessions, lanes, review, vscode

#: The close-out the session itself must speak. A session is finished only when its own reply
#: ends with this exact marker — a side artifact (card, screenshot, ledger row) is never the
#: completion signal.
CLOSE_MARKER = "SESSION CLOSED"

#: The finish instruction typed into a Building session. It carries no answers, only the
#: close-out contract the session itself must satisfy.
FINISH_PROMPT = f"""Finish this task end-to-end now.

Task: {{title}}

Rules:
- Do not ask clarifying questions — decide with the best judgement and the context already in this session.
- If the shared checkout is held, work in an isolated worktree (`navig repo new <slug>`), land through `npm run land`, and verify with the smallest check that proves the work.
- Close out: remove your worktree and branch once landed; leave nothing uncommitted and nothing running.
- Do NOT move your own editor tab. The conductor moves tabs over CDP; your job is only the work and the close-out below.
- End your reply with the close-out card in EXACTLY this shape (it becomes the Review card):
  ### Close-out
  **<headline>** — <one line about what this session was about>
  Delivered:
  - <what shipped, one short line each, max 6>
  Verified: <the smallest check that proves it>
  Remaining: none
- The VERY LAST line of your reply must be exactly:
  {CLOSE_MARKER}
  Write it ONLY when the task is genuinely finished and verified. If anything remains unfinished,
  write it under Remaining and do NOT write {CLOSE_MARKER} — never claim a close you did not verify."""

#: Sent when a session stopped without the marker. It carries the same contract, nothing else.
NUDGE_PROMPT = f"""Your previous turn ended without the close-out marker. Continue the task.

Finish the work, then end your reply with the close-out card:
### Close-out
**<headline>** — <one line about this session>
Delivered:
- <what shipped, max 6>
Verified: <the check that proves it>
Remaining: none

The VERY LAST line must be exactly {CLOSE_MARKER}, and ONLY when the task is genuinely finished
and verified. If anything remains, say what remains and do NOT write {CLOSE_MARKER}.
Do NOT move your own editor tab — the conductor does that over CDP."""

#: How often the conductor re-reads the board while sessions run. Observe reads only the
#: dispatched sessions (one file tail each) plus ``claude agents --json``, so 5 s is cheap.
OBSERVE_POLL_S = 5.0


def _review_card_path(item_id: str, suffix: str = ".md"):
    """Where the short review card lives (operator-readable, outside the repo)."""
    from navig.platform.paths import store_dir

    slug = re.sub(r"[^a-z0-9]+", "-", (item_id or "session").lower()).strip("-")[:80]
    folder = store_dir() / "agentctl" / "reviews"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{slug or 'session'}{suffix}"


def _write_review_card(
    item_id: str,
    card: str,
    *,
    summary: dict[str, Any] | None = None,
    session_id: str = "",
    reviewed_at: str = "",
) -> dict[str, str]:
    """Write the Markdown twin + the rendered magazine card (PNG when Pillow is present)."""
    md_path = _review_card_path(item_id, ".md")
    md_path.write_text(card or "", encoding="utf-8")
    png_path = _review_card_path(item_id, ".png")
    try:
        from navig_agentctl.card import render_card_png

        render_card_png(
            summary or {},
            png_path,
            session_id=session_id,
            reviewed_at=reviewed_at,
        )
    except Exception:  # noqa: BLE001 — a missing Pillow must not fail a verdict
        return {"markdown": str(md_path), "image": ""}
    return {"markdown": str(md_path), "image": str(png_path)}


def attach_ide(*, port: int = 0, product: str = "") -> vscode.IDE:
    """Attach to the running VS Code-family window (typed error when it is not there)."""
    return vscode.IDE.attach(port=port, expected_product=product)


def capabilities() -> dict[str, Any]:
    """Honest per-action status. Unsupported areas are declared, never implied."""
    return {
        "transport": {
            "cdp_attach": "supported",
            "cdp_requires_flag": "--remote-debugging-port on the running editor",
            "cdp_origin_header": "never sent (Chromium ≥136 would reject it)",
            "relaunch_editor": "unsupported by design",
            "close_editor_or_tab": "unsupported by design",
        },
        "board": {
            "read_columns": "supported (editor groups, left to right)",
            "column_semantics": "column 1 = idle queue (nothing running); column 2 = the sessions "
            "actually working, capped at 5 (5-10 working range; 10 caused API ECONNRESET); column 3 = Review (bugs + finished sessions); "
            "column 4 = Later",
            "organize": "supported (`organize`: idle sessions leave column 2 for the queue; a "
            "closed session files into Review; a card past its attempt ceiling files blocked)",
            "read_tabs": "supported",
            "move_tab_between_columns": "supported (Ctrl+Alt+Right/Left via CDP, ~0.3-0.5 s per "
            "column, DOM-verified; no typed/palette fallback — a failed move is MOVE_FAILED)",
            "move_while_session_runs": "supported (verified: the session process stays alive)",
            "manual_lane_override": "supported via `navig agentctl lane <item> <lane>` "
            "(moves the ledger card and the tab)",
        },
        "sessions": {
            "activate_tab": "supported",
            "read_state": "supported (claude agents --json — the same state the Claude Code "
            "sidebar shows — plus one session log per dispatched card)",
            "read_session_id": "supported (webview DOM ∩ live agent ids)",
            "send_finish_prompt": "supported (verified: composer emptied; the prompt requires "
            "the session to end with SESSION CLOSED)",
            "nudge": "supported (bounded per card; asks a session that stopped early to finish "
            "and write SESSION CLOSED)",
            "create_or_resume_forked_session": "unsupported by design (would fork the operator's tab)",
            "terminal_output_capture": "unsupported",
        },
        "review": {
            "close_out_signal": "the session's own final SESSION CLOSED line — a card, screenshot "
            "or ledger row is never accepted as a finish",
            "close_out_verdict": "supported (SESSION CAN BE CLOSED SAFELY / CANNOT)",
            "auto_resolve": "supported (`resolve`: dispatch Building → settle → review → nudge "
            "pending → repeat until Building is empty)",
            "summary_card": "supported (short PNG magazine card + Markdown twin, written to "
            "<store>/agentctl/reviews/ and opened in the Review column)",
            "git_attribution": "session worktrees only; the shared checkout is not attributable",
            "full_test_audit": "unsupported — a verdict covers session closure, not code quality",
        },
        "execution": {
            "run_command": "not implemented in this phase",
            "run_task": "not implemented in this phase",
            "kill_process": "unsupported by design",
        },
    }


def _minute(value: str) -> str:
    return str(value or "")[:16]


def _rows_by_title(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row.get("title") or ""): row for row in items}


def sync_board(
    ide: vscode.IDE,
    store: Any,
    *,
    project_root: str = "",
    sessions: list[claude_sessions.SessionRecord] | None = None,
    agents: dict[str, dict[str, Any]] | None = None,
    enrich: bool = True,
) -> dict[str, Any]:
    """Read the editor's columns into the ledger. The editor is the lane source of truth.

    A row the conductor owns (In Process / Review) keeps its lifecycle lane until the
    operator physically moves its tab — an operator move always wins on the next sync.
    """
    layout = ide.layout()
    agents = agents if agents is not None else claude_sessions.live_agents()
    known_ids = list(agents)
    sessions = sessions if sessions is not None else claude_sessions.scan_sessions()
    try:
        sidebar_rows = ide.sidebar().sessions()
    except vscode.VSCodeError:
        sidebar_rows = []
    existing = {row["item_id"]: row for row in store.lanes()}
    used: set[str] = set()
    title_keys: dict[str, str] = {}
    items: list[dict[str, Any]] = []

    for group in sorted(layout["groups"], key=lambda g: int(g["x"])):
        index = int(group["index"])
        lane = lanes.lane_for_group(index)
        if not lane:
            continue
        tabs = [tab for tab in layout["tabs"] if tab["group"] == index]
        for position, tab in enumerate(tabs):
            tab_title = tab["title"]
            # The sidebar resolves the truncated tab label to the session's full title and id
            # without activating (and therefore resuming) the tab.
            matched = vscode.match_sidebar_rows(sidebar_rows, tab_title)
            match = matched[0] if matched else {}
            title = str(match.get("name") or tab_title)
            session_id = str(match.get("session_id") or "") if len(matched) == 1 else ""
            key = lanes.item_key(title=title)
            if key in used:
                suffix = 2
                while f"{key}#{suffix}" in used:
                    suffix += 1
                key = f"{key}#{suffix}"
            used.add(key)
            title_keys[tab_title] = key
            title_keys[title] = key
            previous = existing.get(key)
            source = "vscode-groups"
            row_lane = lane
            if previous is not None:
                previous_group = previous.get("group_index")
                group_changed = (
                    int(previous_group) if previous_group is not None else -1
                ) != index
                if group_changed:
                    row_lane = lanes.lane_for_group(index)  # operator moved the card
                elif previous.get("lane") in ("in_process", "review"):
                    row_lane = str(previous["lane"])  # conductor owns the lifecycle
                    source = str(previous.get("source") or "conductor")
            store.upsert_lane(
                {
                    "item_id": key,
                    "session_id": session_id or (previous or {}).get("session_id") or "",
                    "lane": row_lane,
                    "title": title,
                    "group_index": index,
                    "project_root": project_root,
                    "source": source,
                    "position": position,
                }
            )
            items.append(store.lane(key) or {})

    if enrich:
        _enrich_active_sessions(ide, store, layout, title_keys, known_ids)

    store.drop_session_aliases()
    # A tab scrolled out of a narrow strip is not rendered, but its session is still live in
    # the sidebar's list: keep that card instead of forgetting it mid-run.
    sidebar_ids = {str(row.get("session_id") or "") for row in sidebar_rows}
    protected = {
        str(row["item_id"])
        for row in store.lanes()
        if str(row.get("session_id") or "") in sidebar_ids
    }
    store.forget_lanes(used | protected)
    rows = [store.lane(key) for key in used]
    return {
        "items": [row for row in rows if row],
        "layout": layout,
        "title_keys": title_keys,
        "agents": agents,
        "sessions": sessions,
        "sidebar": sidebar_rows,
    }


def _tab_move(
    ide: vscode.IDE, title: str, target_group: int
) -> dict[str, Any]:
    """Physically move the tab to its lane's column (best-effort, verified when possible)."""
    if target_group < 0:
        return {"moved": False, "reason": "NO_TARGET_GROUP"}
    try:
        layout = ide.layout()
        want = vscode._normalize_label(title)
        candidates = [
            int(tab["group"])
            for tab in layout["tabs"]
            if want
            and (
                vscode._normalize_label(tab["title"]).startswith(want)
                or want.startswith(vscode._normalize_label(tab["title"]))
            )
        ]
        if len(candidates) > 1:
            return {"moved": False, "reason": "AMBIGUOUS_TARGET"}
        current = candidates[0] if candidates else -1
        if current < 0:
            return {"moved": False, "reason": "TAB_NOT_FOUND"}
        # The store title is the full session name; the tab label is truncated. move_tab
        # activates by prefix, so pass the tab's own label back to it.
        tab_title = next(
            tab["title"]
            for tab in layout["tabs"]
            if vscode._normalize_label(tab["title"]).startswith(want)
            or want.startswith(vscode._normalize_label(tab["title"]))
        )
        return ide.move_tab(tab_title, current, target_group)
    except vscode.VSCodeError as exc:
        return {"moved": False, "reason": exc.code, "detail": exc.message}


def _enrich_active_sessions(
    ide: vscode.IDE,
    store: Any,
    layout: dict[str, Any],
    title_keys: dict[str, str],
    known_ids: list[str],
) -> None:
    """Resolve session ids for each group's frontmost webview (read-only)."""
    for group in layout["groups"]:
        index = int(group["index"])
        title = next(
            (
                tab["title"]
                for tab in layout["tabs"]
                if int(tab["group"]) == index and tab["active"]
            ),
            "",
        )
        key = title_keys.get(title)
        if not key:
            continue
        current = store.lane(key)
        if current is not None and current.get("session_id"):
            continue  # the sidebar already resolved this card; never overwrite it
        try:
            target = ide.visible_webview(index, timeout=3.0)
        except vscode.VSCodeError:
            continue
        view = ide.claude_view(target)
        try:
            payload = view.read_session(known_ids)
        except vscode.VSCodeError:
            continue
        finally:
            view.disconnect()
        found = [sid for sid in (payload.get("session_ids") or []) if sid in known_ids]
        if not found:
            found = [
                sid
                for sid in (payload.get("raw_ids") or [])
                if claude_sessions.find_session(sid) is not None
            ]
        if found:
            store.attach_session(key, found[0], title=title)


def resolve_item(
    ide: vscode.IDE,
    store: Any,
    item: dict[str, Any],
    *,
    sessions: list[claude_sessions.SessionRecord],
    agents: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Activate the item's tab and resolve its session id (the tab must mount first)."""
    title = str(item.get("title") or "")
    group = int(item.get("group_index") if item.get("group_index") is not None else -1)
    if group < 0:
        raise vscode.VSCodeError("TARGET_NOT_FOUND", f"item {title!r} has no editor group")
    ide.activate_tab(title, group)
    target = ide.visible_webview(group)
    view = ide.claude_view(target)
    try:
        if not view.wait_ready():
            raise vscode.VSCodeError(
                "APP_UNRESPONSIVE",
                f"the Claude chat in {title!r} never rendered (session did not resume)",
            )
        # Activation can resume a dormant session, so refresh the live snapshot first.
        fresh_agents = claude_sessions.live_agents()
        if fresh_agents:
            agents = {**agents, **fresh_agents}
        payload = view.read_session(list(agents))
        found = [sid for sid in (payload.get("session_ids") or []) if sid in agents]
        if not found:
            # A dormant tab resumes on activation, so its process may be newer than the
            # snapshot; validate raw DOM ids against the on-disk session log instead.
            found = [
                sid
                for sid in (payload.get("raw_ids") or [])
                if claude_sessions.find_session(sid) is not None
            ]
        session_id = found[0] if found else str(item.get("session_id") or "")
        if session_id:
            store.attach_session(str(item["item_id"]), session_id, title=title)
        record = next((r for r in sessions if r.session_id == session_id), None)
        if record is None and session_id:
            record = claude_sessions.find_session(session_id)
        live = agents.get(session_id) or {}
        return {
            "item_id": str(item["item_id"]),
            "title": title,
            "group": group,
            "session_id": session_id,
            "record": record,
            "live": str(live.get("status") or ""),
            "cwd": (record.cwd if record else "") or str(live.get("cwd") or ""),
            "branch": record.git_branch if record else "",
        }
    finally:
        view.disconnect()


def organize(
    ide: vscode.IDE,
    store: Any,
    *,
    attempts_cap: int = 3,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Make columns 1 and 2 mean what the operator says they mean.

    Column 1 = sessions where nothing is happening (idle queue). Column 2 = the ones
    actually working (the Claude Code sidebar reports a live turn as ``running``), never
    more than the WIP budget. So:

    * a running session stays in In Process — and a running Building card is moved there
      without being prompted again;
    * an idle session that closed itself (``SESSION CLOSED``) files into Review;
    * an idle session that did not close goes back to the Building queue (retry counter
      intact) — until its attempts are exhausted, then it files into Review, blocked;
    * an explicit dependency (sidebar ``needs-input``) files into Review, blocked — it is
      not retried with "finish now".

    The sidebar's session list is the status source, so a tab is never activated just to
    learn whether it is working.
    """
    report: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "kept": [],
        "promoted": [],
        "requeued": [],
        "filed": [],
        "blocked": [],
        "realigned": [],
        "ambiguous": [],
    }
    try:
        sidebar_rows = ide.sidebar().sessions()
    except vscode.VSCodeError:
        sidebar_rows = []
    status_by_id = {
        str(row.get("session_id")): str(row.get("status") or "") for row in sidebar_rows
    }
    rows = store.lanes()
    in_process = [row for row in rows if row.get("lane") == "in_process"]
    building = [row for row in rows if row.get("lane") == "building"]

    def _sid_status(row: dict[str, Any]) -> tuple[str, str]:
        sid = str(row.get("session_id") or "")
        if sid:
            return sid, status_by_id.get(sid, "")
        matched = vscode.match_sidebar_rows(sidebar_rows, str(row.get("title") or ""))
        if not matched:
            return "", ""
        # Several sessions can share a label. A card is only idle if NONE of them is
        # running; needs-input beats idle; identity is attached only when unambiguous.
        for wanted_status in (vscode.SIDEBAR_RUNNING, vscode.SIDEBAR_NEEDS_INPUT):
            hit = next((m for m in matched if str(m.get("status") or "") == wanted_status), None)
            if hit is not None:
                chosen = str(hit.get("session_id") or "")
                if not dry_run and len(matched) == 1 and chosen:
                    store.attach_session(
                        str(row["item_id"]), chosen, title=str(row.get("title") or "")
                    )
                return chosen, wanted_status
        chosen = str(matched[0].get("session_id") or "")
        if not dry_run and len(matched) == 1 and chosen:
            store.attach_session(
                str(row["item_id"]), chosen, title=str(row.get("title") or "")
            )
        return chosen, str(matched[0].get("status") or "")

    def _move(row: dict[str, Any], lane: str, *, reason: str, detail: str) -> None:
        item_id = str(row["item_id"])
        move: dict[str, Any] | None = None
        if not dry_run:
            store.move_lane(item_id, lane, detail=detail, source="conductor")
            if lane == "building":
                store.clear_dispatch(item_id, note=detail)
            try:
                move = _tab_move(ide, str(row.get("title") or ""), lanes.group_for_lane(lane))
            except vscode.VSCodeError as exc:
                move = {"moved": False, "reason": exc.code, "detail": exc.message}
        bucket = "requeued" if lane == "building" else "filed"
        report[bucket].append(
            {
                "item_id": item_id,
                "title": row.get("title"),
                "to": lane,
                "reason": reason,
                "move": move,
            }
        )

    def _block(row: dict[str, Any], sid: str, code: str, detail: str) -> None:
        attempts = store.attempts_for(str(row["item_id"]))
        statement = (
            f"{review.STATEMENT_BLOCKED} — session {(sid or 'unknown')[:8]} "
            f"({row.get('title')!r}): {code}."
        )
        if not dry_run:
            store.save_review(
                str(row["item_id"]),
                session_id=sid,
                verdict=review.BLOCKED,
                statement=statement,
                blockers=[code],
                evidence={
                    "attempts": attempts,
                    "attempts_cap": int(attempts_cap),
                    "detail": detail,
                },
            )
        _move(row, "review", reason=code.lower(), detail=detail)
        report["blocked"].append(
            {"item_id": row["item_id"], "title": row.get("title"), "code": code}
        )

    for row in in_process:
        sid, status = _sid_status(row)
        if status == vscode.SIDEBAR_RUNNING:
            report["kept"].append({"item_id": row["item_id"], "title": row.get("title")})
            continue
        if status in (vscode.SIDEBAR_NEEDS_INPUT, vscode.SIDEBAR_WAITING):
            _block(row, sid, "NEEDS_INPUT", "the session is waiting on a human answer")
            continue
        record = claude_sessions.find_session(sid) if sid else None
        if record is not None and record.closed:
            _move(row, "review", reason="closed", detail="closed itself with SESSION CLOSED")
            continue
        attempts = store.attempts_for(str(row["item_id"]))
        if attempts_cap and attempts >= int(attempts_cap):
            _block(row, sid, "DID_NOT_CLOSE", f"did not close after {attempts} attempt(s)")
            continue
        _move(
            row,
            "building",
            reason="idle-without-close",
            detail=f"idle without SESSION CLOSED — back to the queue (attempt {attempts})",
        )

    for row in building:
        sid, status = _sid_status(row)
        if status == vscode.SIDEBAR_RUNNING:
            # A session the operator started (or a previous dispatch) is working: column 2,
            # no prompt. A manual start is never hidden in the idle queue.
            _move(row, "in_process", reason="running", detail="running — moved to column 2")
            report["promoted"].append({"item_id": row["item_id"], "title": row.get("title")})
            continue
        attempts = store.attempts_for(str(row["item_id"]))
        if attempts_cap and attempts >= int(attempts_cap):
            _block(row, sid, "DID_NOT_CLOSE", f"did not close after {attempts} attempt(s)")

    # Realign: the ledger is the intent, the layout must match it. A move that failed earlier
    # (truncated tab label, focus race) must not leave a card in the wrong column forever.
    layout = ide.layout()
    for row in store.lanes():
        lane = str(row.get("lane") or "")
        target_group = lanes.group_for_lane(lane)
        if target_group < 0:
            continue
        want = vscode._normalize_label(str(row.get("title") or ""))
        if not want:
            continue
        matches = vscode._match_tab_groups(layout["tabs"], str(row.get("title") or ""))
        if len(matches) > 1:
            report["ambiguous"].append(
                {"item_id": row["item_id"], "title": row.get("title"), "matches": matches}
            )
            continue
        actual = matches[0] if matches else -1
        if actual >= 0 and actual != target_group:
            moved = (
                {"moved": False, "reason": "dry-run"}
                if dry_run
                else _tab_move(ide, str(row.get("title") or ""), target_group)
            )
            report["realigned"].append(
                {
                    "item_id": row["item_id"],
                    "title": row.get("title"),
                    "from": actual,
                    "to": target_group,
                    "moved": moved,
                }
            )
    return report


def dispatch(
    ide: vscode.IDE,
    store: Any,
    *,
    limit: int = lanes.DEFAULT_WIP_LIMIT,
    dry_run: bool = True,
    max_dispatches: int = 0,
    project_root: str = "",
    only: list[str] | None = None,
    attempts_cap: int = 3,
) -> dict[str, Any]:
    """Start Building sessions, up to the WIP budget of *actually running* sessions.

    Column 2 means "working", so a slot is consumed by a live busy process only — dormant
    tabs sitting in that column cost nothing. A card past its attempt ceiling is left for
    the organize pass (it files into Review blocked), never re-sent.
    """
    sessions: list[claude_sessions.SessionRecord] = []
    agents = claude_sessions.live_agents()
    snapshot = sync_board(
        ide, store, project_root=project_root, sessions=sessions, agents=agents
    )
    items = snapshot["items"]
    sidebar_rows = snapshot.get("sidebar") or []
    status_by_id = {
        str(row.get("session_id")): str(row.get("status") or "") for row in sidebar_rows
    }
    window_ids = {str(row.get("session_id") or "") for row in items if row.get("session_id")}
    running_ids = {
        sid
        for sid, status in status_by_id.items()
        if status == vscode.SIDEBAR_RUNNING and sid in window_ids
    }

    def _busy(row: dict[str, Any]) -> bool:
        sid = str(row.get("session_id") or "")
        if sid and status_by_id:
            return sid in running_ids
        return bool(sid) and str((agents.get(sid) or {}).get("status") or "") == "busy"

    active = [row for row in store.lanes("in_process") if _busy(row)]
    active_ids = {str(row.get("session_id") or "") for row in active if row.get("session_id")}
    busy_ids = active_ids | running_ids  # include manually started work already in the window
    free = max(0, int(limit) - len(busy_ids))
    building = [row for row in items if row.get("lane") == "building"]
    building.sort(key=lambda r: (int(r.get("group_index") or 0), int(r.get("position") or 0)))
    if only:
        wanted = [needle.lower() for needle in only if needle.strip()]
        building = [
            row
            for row in building
            if any(
                needle in str(row.get("title") or "").lower()
                or needle == str(row.get("item_id") or "").lower()
                for needle in wanted
            )
        ]
    report: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "wip": {"limit": int(limit), "active": len(busy_ids), "free": free},
        "planned": [],
        "dispatched": [],
        "skipped": [],
    }
    budget = free if not max_dispatches else min(free, int(max_dispatches))
    if budget <= 0:
        report["skipped"].append(
            {"reason": "WIP_LIMIT", "detail": f"{len(busy_ids)}/{limit} running"}
        )
        return report

    # Filter BEFORE slicing the budget: an already-dispatched card or an ordinary editor
    # tab must not consume a slot that a dispatchable session could use (observed live:
    # a budget of 4 planned only 3, because the first row was already in flight).
    candidates: list[dict[str, Any]] = []
    for row in building:
        title = str(row.get("title") or "")
        entry = {"item_id": row["item_id"], "title": title, "group": row.get("group_index")}
        attempts = store.attempts_for(str(row["item_id"]))
        if attempts_cap and attempts >= int(attempts_cap):
            report["skipped"].append(
                {**entry, "reason": "ATTEMPTS_EXHAUSTED", "attempts": attempts}
            )
            continue
        if row.get("dispatched_at"):
            report["skipped"].append({**entry, "reason": "ALREADY_DISPATCHED"})
            continue
        sid = str(row.get("session_id") or "")
        if not sid:
            matched = vscode.match_sidebar_rows(sidebar_rows, title)
            if len(matched) != 1:
                # A normal editor tab (image, output panel, scratch file) or an ambiguous
                # label is not a Claude session: never prompt it.
                report["skipped"].append({**entry, "reason": "NOT_A_SESSION"})
                continue
            sid = str(matched[0].get("session_id") or "")
            if not dry_run:
                store.attach_session(str(row["item_id"]), sid, title=title)
        candidates.append(row)

    original_active = {
        int(tab["group"]): tab["title"] for tab in snapshot["layout"]["tabs"] if tab["active"]
    }
    for row in candidates[:budget]:
        title = str(row.get("title") or "")
        entry = {"item_id": row["item_id"], "title": title, "group": row.get("group_index")}
        # Activating a dormant tab resumes its session, so the budget must be re-read now,
        # not only at the top of the loop.
        try:
            fresh_rows = ide.sidebar().sessions()
            running_now = sum(
                1
                for fresh in fresh_rows
                if str(fresh.get("status") or "") == vscode.SIDEBAR_RUNNING
                and str(fresh.get("session_id") or "") in window_ids
            )
        except vscode.VSCodeError:
            running_now = len(running_ids)
        if running_now >= int(limit):
            report["skipped"].append(
                {"reason": "WIP_LIMIT", "detail": f"{running_now}/{limit} running (rechecked)"}
            )
            break
        attempts = store.attempts_for(str(row["item_id"]))
        if attempts_cap and attempts >= int(attempts_cap):
            report["skipped"].append(
                {**entry, "reason": "ATTEMPTS_EXHAUSTED", "attempts": attempts}
            )
            continue
        status = status_by_id.get(str(row.get("session_id") or ""), "")
        if status == vscode.SIDEBAR_RUNNING:
            report["skipped"].append({**entry, "reason": "ALREADY_RUNNING"})
            continue
        if status == vscode.SIDEBAR_NEEDS_INPUT:
            report["skipped"].append({**entry, "reason": "NEEDS_INPUT"})
            continue
        if row.get("dispatched_at"):
            report["skipped"].append({**entry, "reason": "ALREADY_DISPATCHED"})
            continue
        if dry_run:
            report["planned"].append({**entry, "prompt": FINISH_PROMPT.format(title=title)})
            continue
        try:
            ctx = resolve_item(
                ide, store, row, sessions=sessions, agents=agents
            )
        except vscode.VSCodeError as exc:
            report["skipped"].append({**entry, "reason": exc.code, "detail": exc.message})
            continue
        if ctx["live"] == "busy":
            report["skipped"].append({**entry, "reason": "SESSION_BUSY"})
            continue
        # Activating the tab may have resumed a dormant session: recheck the cap right now.
        try:
            fresh_rows = ide.sidebar().sessions()
            running_now = sum(
                1
                for fresh in fresh_rows
                if str(fresh.get("status") or "") == vscode.SIDEBAR_RUNNING
                and str(fresh.get("session_id") or "") in window_ids
            )
        except vscode.VSCodeError:
            running_now = 0
        if running_now >= int(limit):
            report["skipped"].append(
                {"reason": "WIP_LIMIT_RECHECKED", "detail": f"{running_now}/{limit} running after activation"}
            )
            continue
        view = ide.claude_view(ide.visible_webview(int(ctx["group"])))
        try:
            result = view.send(FINISH_PROMPT.format(title=title))
        except vscode.VSCodeError as exc:
            report["skipped"].append({**entry, "reason": exc.code, "detail": exc.message})
            continue
        finally:
            view.disconnect()
        when = utcnow()
        store.mark_dispatched(
            str(row["item_id"]), when, note=f"finish prompt sent ({ctx['session_id'][:8]})"
        )
        move = _tab_move(ide, title, lanes.group_for_lane("in_process"))
        alive = ctx["session_id"] in claude_sessions.live_agents() if move.get("moved") else None
        report["dispatched"].append(
            {
                **entry,
                "session_id": ctx["session_id"],
                "dispatched_at": when,
                "verified": bool(result.get("composer_empty")),
                "tab_moved": move,
                "session_alive_after_move": alive,
            }
        )

    if not dry_run:
        for group, title in original_active.items():
            try:
                ide.activate_tab(title, group)
            except vscode.VSCodeError:
                continue
    return report


def nudge(
    ide: vscode.IDE,
    store: Any,
    *,
    max_attempts: int = 2,
    dry_run: bool = True,
    only: list[str] | None = None,
) -> dict[str, Any]:
    """Ask a session that stopped without SESSION CLOSED to finish and close itself.

    Nudges are bounded per card (``max_attempts``) and only target conductor-dispatched
    In Process cards whose last review is still pending. A card that left real leftovers
    behind (unmerged branch, dirty worktree) is never nudged — the operator must look.
    """
    report: dict[str, Any] = {"dry_run": bool(dry_run), "planned": [], "nudged": [], "skipped": []}
    agents = claude_sessions.live_agents()
    rows = [row for row in store.lanes("in_process") if row.get("dispatched_at")]
    if only:
        wanted = [needle.lower() for needle in only if needle.strip()]
        rows = [
            row
            for row in rows
            if any(
                needle in str(row.get("title") or "").lower()
                or needle == str(row.get("item_id") or "").lower()
                for needle in wanted
            )
        ]
    for row in rows:
        item_id = str(row["item_id"])
        title = str(row.get("title") or "")
        entry = {"item_id": item_id, "title": title, "group": row.get("group_index")}
        prior = store.review_for(item_id)
        if prior is not None and not review.is_pending(prior):
            report["skipped"].append({**entry, "reason": "NOT_PENDING"})
            continue
        attempts = store.attempts_for(item_id)
        if attempts >= int(max_attempts):
            report["skipped"].append({**entry, "reason": "MAX_ATTEMPTS", "attempts": attempts})
            continue
        if dry_run:
            report["planned"].append({**entry, "attempt": attempts + 1})
            continue
        try:
            ctx = resolve_item(ide, store, row, sessions=[], agents=agents)
        except vscode.VSCodeError as exc:
            report["skipped"].append({**entry, "reason": exc.code, "detail": exc.message})
            continue
        if ctx["live"] == "busy":
            report["skipped"].append({**entry, "reason": "SESSION_BUSY"})
            continue
        record = ctx.get("record")
        if record is not None and bool(record.closed):
            report["skipped"].append({**entry, "reason": "ALREADY_CLOSED"})
            continue
        view = ide.claude_view(ide.visible_webview(int(ctx["group"])))
        try:
            result = view.send(NUDGE_PROMPT)
        except vscode.VSCodeError as exc:
            report["skipped"].append({**entry, "reason": exc.code, "detail": exc.message})
            continue
        finally:
            view.disconnect()
        when = utcnow()
        attempt = store.bump_attempt(item_id, when, note=f"nudge #{attempts + 1} sent")
        report["nudged"].append(
            {
                **entry,
                "session_id": ctx["session_id"],
                "attempt": attempt,
                "dispatched_at": when,
                "verified": bool(result.get("composer_empty")),
            }
        )
    return report


def observe(
    ide: vscode.IDE,
    store: Any,
    *,
    agents: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Settle finished In Process rows into Review; never assume idle means finished.

    Reads one session log per dispatched card (not the whole project): this is the
    status check that must stay quick — the same live state the Claude Code sidebar shows.
    """
    agents = agents if agents is not None else claude_sessions.live_agents()
    try:
        sidebar_rows = ide.sidebar().sessions()
    except vscode.VSCodeError:
        sidebar_rows = []
    status_by_id = {
        str(row.get("session_id")): str(row.get("status") or "") for row in sidebar_rows
    }
    report: dict[str, Any] = {"settled": [], "waiting": [], "unresolved": []}
    for row in store.lanes("in_process"):
        item_id = str(row["item_id"])
        if not row.get("dispatched_at"):
            continue  # an operator-placed card, not a conductor dispatch
        session_id = str(row.get("session_id") or "")
        if not session_id:
            report["unresolved"].append(
                {"item_id": item_id, "title": row.get("title"), "reason": "SESSION_UNRESOLVED"}
            )
            continue
        record = claude_sessions.find_session(session_id)
        if record is None:
            report["unresolved"].append(
                {"item_id": item_id, "title": row.get("title"), "reason": "NO_SESSION_LOG"}
            )
            continue
        status = status_by_id.get(session_id, "")
        live = str((agents.get(session_id) or {}).get("status") or "")
        if status == vscode.SIDEBAR_RUNNING or (not status and live == "busy"):
            report["waiting"].append(
                {"item_id": item_id, "title": row.get("title"), "reason": "BUSY"}
            )
            continue
        # Strict freshness: a completed turn must be written AFTER the dispatch instant,
        # not merely in the same minute (second precision, no equality pass).
        written_after = record.last_active > str(row.get("dispatched_at"))[:19]
        if not written_after:
            report["waiting"].append(
                {"item_id": item_id, "title": row.get("title"), "reason": "NO_NEW_TURN"}
            )
            continue
        store.move_lane(
            item_id,
            "review",
            detail=f"settled {utcnow()} (turn written after dispatch)",
            source="conductor",
        )
        report["settled"].append(
            {"item_id": item_id, "title": row.get("title"), "session_id": session_id}
        )
    return report


def review_item(
    store: Any,
    row: dict[str, Any],
    *,
    sessions: list[claude_sessions.SessionRecord] | None = None,
    agents: dict[str, dict[str, Any]] | None = None,
    project_root: str = "",
    ide: vscode.IDE | None = None,
    move: bool = False,
    attempts_cap: int = 3,
) -> dict[str, Any]:
    """Run the review engine for one row, persist the verdict and file the card."""
    sessions = sessions if sessions is not None else claude_sessions.scan_sessions()
    agents = agents if agents is not None else claude_sessions.live_agents()
    title = str(row.get("title") or "")
    session_id = str(row.get("session_id") or "")
    record = next((r for r in sessions if r.session_id == session_id), None)
    if record is None and not session_id:
        matched = claude_sessions.match_title(sessions, title)
        if matched is not None:
            record = matched
            session_id = matched.session_id
            store.attach_session(str(row["item_id"]), session_id, title=title)
    if record is None and session_id:
        record = claude_sessions.find_session(session_id)
    live = str((agents.get(session_id) or {}).get("status") or "")
    cwd = (record.cwd if record else "") or str(row.get("project_root") or project_root)
    branch = record.git_branch if record else ""
    evidence_git = review.git_evidence(cwd, branch)
    verdict = review.review_session(
        session_id=session_id,
        title=title,
        about=record.first_prompt if record else "",
        live=live,
        state=record.state if record else "",
        closed=bool(record.closed) if record else False,
        last_text=record.last_text if record else "",
        last_activity=record.last_active if record else "",
        dispatched_at=str(row.get("dispatched_at") or ""),
        cwd=cwd,
        branch=branch,
        git=evidence_git,
    )
    store.save_review(
        str(row["item_id"]),
        session_id=session_id,
        verdict=verdict["verdict"],
        statement=verdict["statement"],
        blockers=[b["code"] for b in verdict["blockers"]],
        evidence={**verdict["evidence"], "summary": verdict.get("summary")},
    )
    card_files = _write_review_card(
        str(row["item_id"]),
        str(verdict.get("card") or ""),
        summary=verdict.get("summary"),
        session_id=session_id,
        reviewed_at=str(verdict.get("reviewed_at") or ""),
    )
    card_path = card_files.get("image") or card_files.get("markdown") or ""
    # Safe → Review (done). Pending (stopped without SESSION CLOSED) → back to the Building
    # queue for another attempt, unless the attempt ceiling is reached: then it files into
    # Review, visibly blocked. Real leftovers → Review, visibly blocked, for the operator.
    attempts = store.attempts_for(str(row["item_id"]))
    if verdict["verdict"] == review.SAFE:
        target_lane = "review"
        detail = "review: safe to close"
    elif review.is_pending(verdict):
        if attempts_cap and attempts >= int(attempts_cap):
            blockers = [*verdict["blockers"], {"code": "DID_NOT_CLOSE", "message": "attempt ceiling reached"}]
            codes = ", ".join(blocker["code"] for blocker in blockers)
            statement = (
                f"{review.STATEMENT_BLOCKED} — session {(session_id or 'unknown')[:8]}"
                + (f" ({title!r})" if title else "")
                + f": {codes}."
            )
            store.save_review(
                str(row["item_id"]),
                session_id=session_id,
                verdict=review.BLOCKED,
                statement=statement,
                blockers=[blocker["code"] for blocker in blockers],
                evidence={**verdict["evidence"], "attempts": attempts},
            )
            verdict = {
                **verdict,
                "verdict": review.BLOCKED,
                "statement": statement,
                "blockers": blockers,
                "blocker_codes": [blocker["code"] for blocker in blockers],
            }
            target_lane = "review"
            detail = f"review: did not close after {attempts} attempt(s)"
        else:
            target_lane = "building"
            detail = f"review: no SESSION CLOSED — back to the queue (attempt {attempts})"
    else:
        target_lane = "review"
        detail = "review: blocked — operator action needed"
    store.move_lane(str(row["item_id"]), target_lane, detail=detail)
    if target_lane == "building":
        store.clear_dispatch(str(row["item_id"]), note=detail)
    tab_move: dict[str, Any] | None = None
    card_open: dict[str, Any] | None = None
    review_group = lanes.group_for_lane("review")
    if move and ide is not None:
        tab_move = _tab_move(ide, title, lanes.group_for_lane(target_lane))
        if target_lane == "review":
            try:
                card_open = ide.open_card(card_path, review_group)
            except vscode.VSCodeError as exc:
                card_open = {"opened": False, "reason": exc.code, "detail": exc.message}
    return {
        **verdict,
        "item_id": row["item_id"],
        "lane": target_lane,
        "tab_move": tab_move,
        "card_path": card_path,
        "card_files": card_files,
        "card_open": card_open,
    }


def review_items(
    store: Any,
    *,
    item_ids: list[str] | None = None,
    review_all: bool = False,
    ide: vscode.IDE | None = None,
    move: bool = False,
    attempts_cap: int = 3,
) -> list[dict[str, Any]]:
    """Review given items, every unreviewed Review card, or the whole board."""
    rows = store.lanes()
    if item_ids:
        wanted = set(item_ids)
        rows = [row for row in rows if row["item_id"] in wanted]
    elif not review_all:
        reviewed = set(store.reviews())
        rows = [
            row
            for row in rows
            if row.get("lane") == "review"
            and row["item_id"] not in reviewed
            and row.get("dispatched_at")  # conductor-settled only; operator cards are theirs
        ]
    # Only unresolved titles need a project-wide scan; a resolved session is one file.
    need_scan = any(not str(row.get("session_id") or "") for row in rows)
    sessions = claude_sessions.scan_sessions() if need_scan else []
    agents = claude_sessions.live_agents()
    return [
        review_item(
            store,
            row,
            sessions=sessions,
            agents=agents,
            ide=ide,
            move=move,
            attempts_cap=attempts_cap,
        )
        for row in rows
    ]


def questions(ide: vscode.IDE) -> list[dict[str, Any]]:
    """Sessions waiting for a human answer, with the question they are asking.

    The sidebar reports ``waiting``/``needs-input`` while a question card is open. The
    conductor cannot answer judgement questions on its own; surfacing them (title, session
    id, the tail of the asking turn) is what makes answering them the operator's first move.
    """
    try:
        rows = ide.sidebar().sessions()
    except vscode.VSCodeError:
        return []
    waiting: list[dict[str, Any]] = []
    for row in rows:
        status = str(row.get("status") or "")
        if status not in (vscode.SIDEBAR_NEEDS_INPUT, vscode.SIDEBAR_WAITING):
            continue
        session_id = str(row.get("session_id") or "")
        record = claude_sessions.find_session(session_id) if session_id else None
        waiting.append(
            {
                "session_id": session_id,
                "title": str(row.get("name") or ""),
                "status": status,
                "time": str(row.get("time") or ""),
                "question": (record.last_text or "")[-1500:] if record is not None else "",
            }
        )
    return waiting


def answer_question(
    ide: vscode.IDE,
    *,
    title: str = "",
    option: str = "",
    text: str = "",
) -> dict[str, Any]:
    """Answer one session's open question card (option click + submit), verified.

    This is the only way the conductor touches a question: it selects a real option in the
    card and verifies it was selected, then submits. It never guesses an option, never types
    into a composer, and never answers when the title is ambiguous.
    """
    rows = ide.sidebar().sessions()
    matched = vscode.match_sidebar_rows(rows, title) if title else []
    if len(matched) != 1:
        raise vscode.VSCodeError(
            "TARGET_NOT_FOUND" if not matched else "AMBIGUOUS_TARGET",
            f"no single session matches {title!r}",
            {"candidates": [row.get("name") for row in matched]},
        )
    name = str(matched[0].get("name") or "")
    layout = ide.layout()
    groups = vscode._match_tab_groups(layout["tabs"], name)
    if len(groups) != 1:
        raise vscode.VSCodeError(
            "AMBIGUOUS_TARGET" if groups else "TARGET_NOT_FOUND",
            f"no single tab matches {name!r}",
            {"groups": groups},
        )
    group = groups[0]
    tab = next(
        tab
        for tab in layout["tabs"]
        if int(tab["group"]) == group
        and vscode._normalize_label(tab["title"]) in vscode._normalize_label(name)
    )
    ide.activate_tab(tab["title"], group)
    view = ide.claude_view(ide.visible_webview(group))
    try:
        result = view.answer_question(option=option, text=text)
    finally:
        view.disconnect()
    return {"session_id": matched[0].get("session_id"), "title": name, **result}


def board(store: Any, *, wip_limit: int = lanes.DEFAULT_WIP_LIMIT) -> dict[str, Any]:
    """The persisted four-lane view with verdicts attached."""
    return lanes.build_board(store.lanes(), wip_limit=wip_limit, reviews=store.reviews())


def conduct(
    ide: vscode.IDE,
    store: Any,
    *,
    limit: int = lanes.DEFAULT_WIP_LIMIT,
    max_dispatches: int = 0,
    max_minutes: float = 20.0,
    dry_run: bool = False,
    project_root: str = "",
    only: list[str] | None = None,
    auto: bool = False,
    attempts_cap: int = 3,
) -> dict[str, Any]:
    """One supervised run of the whole process.

    Each round: **organize** the columns (idle sessions out of In Process; closed ones to
    Review), start as many Building sessions as the WIP budget allows, wait for their turns
    to settle, review them, and repeat while Building still has work. A session that stops
    without ``SESSION CLOSED`` goes back to the Building queue for another attempt, bounded
    by ``attempts_cap``. It never dispatches beyond ``max_dispatches`` and never runs longer
    than ``max_minutes`` — a bounded process, not a daemon.
    """
    deadline = time.monotonic() + max(1.0, float(max_minutes)) * 60.0
    report: dict[str, Any] = {
        "started_at": utcnow(),
        "limit": int(limit),
        "dry_run": bool(dry_run),
        "auto": bool(auto),
        "attempts_cap": int(attempts_cap),
        "organize": [],
        "dispatch": [],
        "reviews": [],
        "rounds": 0,
    }
    dispatched_total = 0
    while time.monotonic() < deadline:
        report["rounds"] += 1
        organization = organize(ide, store, attempts_cap=attempts_cap, dry_run=dry_run)
        report["organize"].append(organization)
        remaining = 0 if not max_dispatches else max(0, int(max_dispatches) - dispatched_total)
        if max_dispatches and remaining <= 0:
            break
        dispatch_report = dispatch(
            ide,
            store,
            limit=limit,
            dry_run=dry_run,
            max_dispatches=remaining,
            project_root=project_root,
            only=only,
            attempts_cap=attempts_cap,
        )
        report["dispatch"].append(dispatch_report)
        dispatched_total += len(dispatch_report["dispatched"])
        if dry_run:
            report["board"] = board(store, wip_limit=limit)
            return report
        busy = [row for row in store.lanes("in_process") if row.get("dispatched_at")]
        building_count = board(store, wip_limit=limit)["counts"]["building"]
        if building_count == 0 and not busy:
            break
        if not busy and not dispatch_report["dispatched"]:
            break  # nothing running, nothing startable (all at the attempt ceiling)
        settled = False
        while time.monotonic() < deadline:
            observed = observe(ide, store)
            if observed["settled"]:
                settled = True
                break
            busy = [row for row in store.lanes("in_process") if row.get("dispatched_at")]
            if not busy:
                settled = True
                break
            time.sleep(OBSERVE_POLL_S)
        if not settled:
            break
        new_reviews = review_items(
            store, ide=ide, move=True, attempts_cap=attempts_cap
        )
        report["reviews"].extend(new_reviews)
        if not auto and any(review.is_pending(verdict) for verdict in new_reviews):
            break
        if max_dispatches and dispatched_total >= int(max_dispatches):
            break
    report["board"] = board(store, wip_limit=limit)
    report["finished_at"] = utcnow()
    return report
