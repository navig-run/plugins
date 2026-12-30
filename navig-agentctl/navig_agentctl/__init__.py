"""navig-agentctl — the Agent Control Center (devops section).

Phase 1 (Observer): a read-only view over what is already true — live agent
sessions, git worktrees and task records — exposed as deck routes, a CLI
(``navig agentctl``) and the Control Center OS tile.

The Agent Monitor (0.4.0) adds the run ledger: sessions, subagents, commands and
``npm run land`` as persistent, verified, redacted execution records.

The Session Conductor (0.5.0) turns the operator's four VS Code editor columns into
a live board — Building → In Process (WIP 5) → Review → Later — dispatches a finish
instruction into a Building session's own chat tab over CDP, waits for the turn to
settle, and reviews it. The review engine is the only component allowed to say
``SESSION CAN BE CLOSED SAFELY`` — and now requires the session to close itself by ending its own reply with ``SESSION CLOSED``; a card or screenshot is not a finish. ``nudge``/``resolve`` keep asking bounded times until every card closes. It never closes, kills or relaunches the editor.
"""

__version__ = "0.6.0"
