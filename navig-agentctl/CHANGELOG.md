# Changelog — navig-agentctl

## 0.6.0 — 2026-10-21

- **Close-out is spoken by the session itself.** The finish prompt (and every `nudge`) now
  instructs the AI to end its reply with the exact final line `SESSION CLOSED`, and only when
  the task is genuinely finished. The review accepts no other completion signal: a card, a
  screenshot or a ledger row is never a finish (`NO_CLOSE_MARKER` until the session says it).
  The parser is strict — the last non-blank line, case-sensitive, wrapping/trailing whitespace
  only — so an embedded mention, a lowercase claim, a quoted instruction or the prompt echo
  does not resolve a card.
- **Columns mean execution, not intent.** Column 1 is the *idle queue* (no live process);
  column 2 is the sessions *actually working*, capped at **8** and counted from live busy
  processes (manual starts included, never stale dispatch stamps); column 3 Review; column 4
  Later (never dispatched). `organize` enforces it: idle sessions leave column 2 for the queue,
  closed sessions file into Review, and a card past its attempt ceiling files blocked.
  Stopped-without-marker sessions are requeued through column 1 (max 3 total sends), and one
  blocked card never stops the rest of the queue.
- **`navig agentctl nudge` / `navig agentctl resolve`.** `nudge` re-asks a pending In Process
  session (bounded per card via store schema v4 `attempts`) and never touches a card whose
  review found real leftovers. `resolve` is the auto loop — dispatch Building → settle →
  review → nudge pending → repeat until Building is empty (or the time ceiling), so the run
  resolves every card instead of stopping at the first session that stopped early.
- **Store schema v4** (additive): `session_lane.attempts`, migrated in place on a v3 ledger.

## 0.5.0 — 2026-10-20

- **New — the Session Conductor (Agent Control Center phase 3, scoped).** The operator's four
  VS Code editor columns are read as a live board: **Building → In Process (WIP 5) → Review →
  Later**. `navig agentctl scan/lanes` sync the ledger; `dispatch` types a finish instruction
  into a Building session's *own* chat tab (CDP, no `Origin` header, never relaunch/close);
  `observe` settles a turn only when `claude agents --json` is idle **and** a turn was written
  after the dispatch; `review` is the only component allowed to emit
  `SESSION CAN BE CLOSED SAFELY`, with typed blockers for a busy/open/unfinished turn, an
  unmerged branch, a dirty session worktree or a land claim git cannot prove.
- **New** lane ledger (store schema v3, additive): `session_lane` + `session_review`. WIP is
  counted from dispatches, so the operator's In Process column may hold dormant tabs without
  consuming a slot. The shared checkout is never attributed to a session — only its own
  `.dev/worktrees/<slug>` is judged.
- **New** deck surface: `GET /api/deck/agents/lanes[?wip=]`, annotation-only
  `POST /api/deck/agents/lanes/{item_id}`, `POST /api/deck/agents/lanes/review`. No route can
  dispatch, execute, close or relaunch anything.
- **Fixed** (measured on a live VS Code 1.142.0 window): Chromium ≥136 rejects CDP handshakes
  carrying `Origin`, so the transport speaks CDP directly through `websockets`; the four
  renderer/utility children that inherit `--remote-debugging-port` are deduped to the parent;
  scrolled tab strips report negative x, so a group is resolved with `closest()`; typing uses
  CDP `Input.insertText` (DOM `execCommand` does not update the composer's React state); a
  contenteditable renders blank lines as extra newlines, so the post-send check is
  whitespace-normalised.
- **New — lane transitions are physical.** `navig agentctl lane` and the conductor move the
  actual editor tab to the lane's column: the `Ctrl+Alt+Right`/`Left` keybinding measured
  ~0.3-0.5 s per column with a command-palette fallback (~1.3-2 s), and the postcondition is
  re-read from the DOM. Moving a tab does not stop a running session (verified while busy):
  dispatch files the turn into In Process, a safe review files it into Review, and
  `lane <title> later` empties a stale Building column (Later is never dispatched).
- **Sidebar is the status + identity source.** The Claude Code sidebar session list exposes `sessions-list-row-<session-id>`, the full session title and `data-status-dot` (`running`/`unread`/`idle`/`needs-input`). One read of it resolves every editor tab (no tab activation, so dormant sessions are never resumed just to learn their state), gives the authoritative working status, and lets duplicate labels fail closed instead of binding a verdict to the wrong conversation.\n- **New — the review card.** A verdict now writes a short magazine card next to the Markdown
  twin under `<store>/agentctl/reviews/`: verdict pill, headline, one "about" line, at most six
  delivered bullets and a verification footer, rendered deterministically from the session's
  own close-out report (no extra model call). The PNG opens natively in the Review column; a
  re-review reopens it (VS Code caches open images). `about` skips machine noise and falls back
  to the session title.
- **Faster status checks.** `observe` reads one session log per dispatched card plus
  `claude agents --json` (the same state the Claude Code sidebar shows) and polls every 5 s;
  `review` scans the project only for unresolved cards; `dispatch` no longer scans it at all.
- **Tests**: 191 mocked/integration tests in the plugin suite (transport guards, identity,
  layout, webview driver, lane maths, store v2→v3 migration, dispatch/observe/review, CLI +
  route contracts), plus a live pilot recorded in `docs/session-conductor.md`.

## 0.4.3 — 2026-10-20

- **Fixed** the declared core floor: `navig>=0.1.0` claimed compatibility with a version that
  was never published (the oldest on PyPI is 2.4.14), so it constrained nothing — pip would
  install this against a core without `navig.store.base.utcnow`, which `registry.py` and
  `runs.py` both call, and the plugin would then raise ImportError at first use. Raised to
  `navig>=3.26.0`, the first published core that ships that symbol (3.25.0's
  `store/base.py` has no `utcnow`; 3.26.0 does — inspected from the wheels, not assumed).
  `scripts/check_plugin_core_floor.py` now verifies this plugin against the real 3.26.0 wheel.

## 0.4.2 — 2026-10-17

- **Fixed** `navig agentctl runs` printed "N failed/unacknowledged" counting interrupted
  runs — the same mislabel as the Dock counter (fixed in 0.4.1); interrupted runs are now
  named as their own count.

## 0.4.1 — 2026-10-17

- **Fixed** three honesty defects found in live use, measured after one day:
  (a) the Dock printed "N failed" counting interrupted runs and never-observed background
  launches (62 phantom failures in 24 h) — `failed_unacked` now counts only `failed`;
  (b) a stall was claimed from silence alone, so sessions idling between tool calls were
  flagged — a stall is now only ever claimed while the run's own process is verified
  **alive**, an unprovable claim is retracted, and its detail refreshes to the real idle
  time instead of freezing at the first flag;
  (c) a hook-only launch whose completion was never observed closes as `ended` (unknown
  finish), not `interrupted` (died).

## 0.4.0 — 2026-10-16

- **Added** the **Agent Monitor** — a run ledger for Claude Code sessions, subagents, long
  commands and `npm run land`. `POST /api/deck/agents/events` (idempotent, all-or-nothing) and
  `GET /api/deck/agents/runs[/summary|/{id}]` + `POST …/{id}/ack`; schema v2 adds the `run` and
  `run_event` tables (additive migration). A reaper marks stalled runs and vanished PIDs
  (`interrupted`, never guessed `failed`) and drains events a producer spooled while the daemon
  was down.
- **Added** a fail-open Claude Code hook adapter (`python -m navig_agentctl.hook`) mapping the
  documented lifecycle hooks; `Stop` is a turn end, never a run end; background Bash is
  `launched` (completion unknown). `navig agentctl hooks install|status|uninstall` edits Claude
  Code settings diff-first and never touches other hooks.
- **Added** `navig agentctl run -- <cmd>`: real PID/exit code, redacted log, `--verify`,
  `--stall-after`, `--detach`; `npm run land` is recognised and its milestones are read from the
  land script's own event file, with git verification of the result.
- **Added** `navig agentctl runs|show|ack`; the Control Center OS tile gains a **Runs** tab and
  the Dock gains a live chip.
- **Fixed** a spool drain past its 2000-event cap kept only that batch and deleted the rest; the
  remainder now stays claimed for the next pass (every event, in order, exactly once).
- **Security** secrets are redacted on ingest, in log files, and again on read; a run's log is
  only served from the monitor's own log directory (a client-supplied path can never read an
  arbitrary file).

## 0.3.0 — 2026-10-14

- **Added** Phase 2b — the task-binding ledger: `GET/POST /api/deck/agents/bindings` +
  `DELETE /api/deck/agents/bindings/{task_ref}` (one active claim per task ref; rebind moves
  the owner; release stamps `released_at` and the ledger survives for `?all=1` history). CLI:
  `navig agentctl bindings|bind|unbind`. Control Center shows per-task `claimed/unclaimed`
  chips and `owns <task>` lines on session rows. Malformed refs/ids fail closed (400, never a
  partial write); a down store answers 500, never a phantom-empty list.
- **Changed** heartbeat 400 rejections log a warning (the `_reject` helper, shared with
  bindings) — a silently-retried bad payload can no longer hide.

## 0.2.0 — 2026-10-14

- **Added** Phase 2a — `POST /api/deck/agents/heartbeat`: the extension annotates workspace /
  editor / roster context into the session registry. Daemon-owned `state`, `pid`, `reason` and
  `last_seen_at` are never written (a heartbeating dead session still ages into `stale`);
  malformed bodies are 400, never a partial write. The fixture records the mounted contract in
  the same change.

## 0.1.0 — 2026-10-13

- **Added** Agent Control Center, Phase 1 (Observer): `navig agentctl sessions|worktrees|tasks|status`,
  deck routes `GET /api/deck/agents/{sessions,worktrees,tasks}`, and the `agentctl` module tile.
- **Added** `AgentCtlStore` (`agentctl.db`): persistent session ledger with state-change events,
  plus task-ownership bindings (read-only in Phase 1).
- Read-only by design: wraps `navig procs` / `navig repo` / BoardStore / work.db readers; never
  launches, kills, merges or deploys.
- **The close-out card is the session's own words.** Finish/nudge prompts require an exact
  `### Close-out` block (headline, Delivered bullets, Verified, Remaining) whose very last line
  is `SESSION CLOSED`; a close without that block is blocked with `NO_CLOSE_OUT_CARD`. The Review
  card keeps the session title/first prompt as identity and renders Delivered/Verified/Remaining
  from the session itself.
- **Tabs move only through the verified keybinding.** The command-palette/text fallback for
  moving a tab is removed: it could type `Move Editor into Previous Group` into a session
  composer and the AI executed it as a task. A failed move is `MOVE_FAILED`, never typed text.
- **Questions get answered.** `questions` surfaces waiting sessions with the asking turn
  (`waiting`/`needs-input`); `answer --option` clicks the real option in the question card,
  verifies it is selected, and submits — no guessing, no composer typing.