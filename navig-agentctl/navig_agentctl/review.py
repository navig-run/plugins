"""Review engine — the only component allowed to say a session can be closed.

A session is *not* one because a conversation ended, because the model claimed success, or
because a tab looks quiet. The verdict is built from two independent observations:

1. **The live view** — ``claude agents --json``: the session must be idle, not working.
2. **The repository** — git, read in the session's own cwd: an unmerged branch or a dirty
   session worktree are real leftovers, not claims. The shared checkout is deliberately
   exempt from the dirty check (other agents hold it by design; dirt there is not
   attributable to this session).

The output is a sentence a human reads, and it is exact:

* ``SESSION CAN BE CLOSED SAFELY`` — every check passed.
* ``SESSION CANNOT BE CLOSED SAFELY`` — one or more typed blockers, each with evidence.

The engine reviews *session closure*, not code quality: it does not re-run the full test
suite, and it says so in its evidence so nobody mistakes a green verdict for a full audit.
"""

from __future__ import annotations

import re
import subprocess
from typing import Any

from navig.store.base import utcnow
from navig_agentctl.close_marker import is_close_marker

SAFE = "safe_to_close"
BLOCKED = "blocked"

STATEMENT_SAFE = "SESSION CAN BE CLOSED SAFELY"
STATEMENT_BLOCKED = "SESSION CANNOT BE CLOSED SAFELY"

#: The session's own spoken close-out. The only completion signal the review accepts:
#: a card, screenshot or ledger row written beside the session is NOT a finish.
CLOSE_MARKER_RE = re.compile(r"SESSION\s+CLOSED", re.IGNORECASE)

#: Blockers that mean "not done yet" (the conductor should keep working) rather than
#: "left something real behind" (the operator must look).
PENDING_BLOCKERS = {
    "SESSION_BUSY",
    "TURN_OPEN",
    "NO_NEW_TURN",
    "NO_CLOSE_MARKER",
    "NO_CLOSE_OUT_CARD",
    "NO_FINAL_REPORT",  # legacy rows written before the SESSION CLOSED contract
    "SESSION_UNRESOLVED",
}

GIT_TIMEOUT_S = 30


def _git(cwd: str, *args: str, timeout: float = GIT_TIMEOUT_S) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _is_session_worktree(cwd: str) -> bool:
    normalized = (cwd or "").replace("\\", "/").lower()
    return "/.dev/worktrees/" in normalized


def _repo_root(cwd: str) -> str:
    code, out, _ = _git(cwd, "rev-parse", "--show-toplevel")
    return out if code == 0 else ""


def git_evidence(cwd: str, branch: str = "") -> dict[str, Any]:
    """Read-only git facts about the session's working tree. Missing cwd is honest unknown."""
    evidence: dict[str, Any] = {"cwd": cwd, "checked": False, "errors": []}
    if not cwd:
        evidence["errors"].append("session has no recorded cwd")
        return evidence
    root = _repo_root(cwd)
    if not root:
        evidence["errors"].append("not a git work tree")
        return evidence
    evidence.update({"checked": True, "repo_root": root, "worktree": root})
    code, current, _ = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    evidence["branch"] = current if code == 0 else (branch or "")
    code, head, _ = _git(cwd, "rev-parse", "HEAD")
    evidence["head"] = head if code == 0 else ""
    code, status, _ = _git(cwd, "status", "--porcelain")
    dirty = [line for line in (status.splitlines() if code == 0 else []) if line.strip()]
    evidence["dirty_count"] = len(dirty)
    evidence["dirty_sample"] = dirty[:5]
    code, main_ref, _ = _git(cwd, "rev-parse", "--verify", "origin/main")
    evidence["origin_main"] = main_ref if code == 0 else ""
    if evidence.get("head") and evidence["origin_main"]:
        code, _, _ = _git(cwd, "merge-base", "--is-ancestor", "HEAD", "origin/main")
        evidence["head_on_origin_main"] = code == 0
    if evidence.get("branch"):
        code, _, _ = _git(cwd, "rev-parse", "--verify", f"refs/heads/{evidence['branch']}")
        evidence["branch_exists"] = code == 0
    shell = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    evidence["git_common_dir"] = shell[1] if shell[0] == 0 else ""
    return evidence


def worktree_leftovers(repo_root: str, branch: str) -> list[str]:
    """Worktrees (from ``git worktree list``) still sitting on *branch*."""
    if not repo_root or not branch:
        return []
    code, out, _ = _git(repo_root, "worktree", "list", "--porcelain")
    if code != 0:
        return []
    leftovers: list[str] = []
    current: dict[str, str] = {}
    for line in out.splitlines() + [""]:
        if not line.strip():
            if current.get("branch") and _branch_matches(current["branch"], branch):
                leftovers.append(current.get("worktree", ""))
            current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    return [path for path in leftovers if path]


def _branch_matches(ref: str, branch: str) -> bool:
    name = ref.replace("refs/heads/", "").strip()
    return bool(name) and (name == branch or name.endswith(f"/{branch}"))


def _short(session_id: str) -> str:
    return (session_id or "unknown")[:8]


def _blocker(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


_LAND_CLAIM = re.compile(
    r"(landed (?:on|as|to) (?:`?origin/)?main|landed as `?[0-9a-f]{7,}|merged (?:to|into) "
    r"(?:`?origin/)?main|PR #\d+ (?:landed|merged))",
    re.IGNORECASE,
)


def _claims_land(text: str) -> bool:
    return bool(_LAND_CLAIM.search(text or ""))


def review_session(
    *,
    session_id: str = "",
    title: str = "",
    about: str = "",
    live: str = "",
    state: str = "",
    closed: bool = False,
    last_text: str = "",
    last_activity: str = "",
    dispatched_at: str = "",
    cwd: str = "",
    branch: str = "",
    git: dict[str, Any] | None = None,
    quality_checked: bool = False,
) -> dict[str, Any]:
    """Build the verdict for one session. Pure except for the git read (injectable).

    The completion signal is the session's own spoken marker (``SESSION CLOSED``). A card,
    screenshot or ledger row written beside the session is never accepted as a finish.
    """
    evidence = git if git is not None else git_evidence(cwd, branch)
    blockers: list[dict[str, str]] = []
    closed = is_close_marker(last_text or "")

    resolved = bool((session_id or "").strip())
    if not resolved:
        blockers.append(
            _blocker(
                "SESSION_UNRESOLVED",
                "the tab title did not resolve to a Claude Code session id; open the tab "
                "once (so its webview mounts) and review again",
            )
        )

    live_state = (live or "").strip().lower()
    if live_state == "busy" or (state or "") == "working":
        blockers.append(
            _blocker("SESSION_BUSY", "the session is still working; a running turn is not a close-out")
        )
    elif live_state and live_state not in ("idle", "waiting"):
        blockers.append(_blocker("SESSION_STATE_UNKNOWN", f"unrecognised live state {live_state!r}"))

    if (state or "") == "awaiting-tool-result":
        blockers.append(
            _blocker(
                "TURN_OPEN",
                "the last record is an unanswered user turn (awaiting tool result / model)",
            )
        )

    if dispatched_at and last_activity and last_activity != "unknown":
        # Second precision, strict: a turn written in the same minute but before the dispatch
        # is not a fresh turn (observe already uses this rule).
        if str(last_activity)[:19] <= str(dispatched_at)[:19]:
            blockers.append(
                _blocker(
                    "NO_NEW_TURN",
                    f"no turn was written after dispatch ({last_activity} < {dispatched_at})",
                )
            )

    if not closed:
        blockers.append(
            _blocker(
                "NO_CLOSE_MARKER",
                "the session's last turn does not end with SESSION CLOSED — it has not declared "
                "itself finished; nudge it instead of filing it",
            )
        )
    elif not parse_close_out(last_text or ""):
        blockers.append(
            _blocker(
                "NO_CLOSE_OUT_CARD",
                "the session closed without writing its close-out card (### Close-out with "
                "headline, Delivered bullets, Verified, Remaining) — the Review card is the "
                "session's own words, so ask it for the card instead of synthesising one",
            )
        )

    if evidence.get("checked"):
        worktree = str(evidence.get("worktree") or cwd or "")
        in_session_worktree = _is_session_worktree(cwd) or _is_session_worktree(worktree)
        evidence["attribution"] = (
            "session worktree" if in_session_worktree else "shared checkout (not attributable)"
        )
        # Only a session's OWN worktree is attributable. The shared checkout is held by
        # other agents by design, so its dirt/branch cannot sentence this session's work.
        if in_session_worktree:
            head_on_main = evidence.get("head_on_origin_main")
            current_branch = str(evidence.get("branch") or branch or "")
            if head_on_main is False and current_branch not in ("main", "master", "", "HEAD"):
                if evidence.get("branch_exists", True):
                    blockers.append(
                        _blocker(
                            "BRANCH_NOT_MERGED",
                            f"branch {current_branch!r} is not an ancestor of origin/main",
                        )
                    )
                elif _claims_land(last_text):
                    # The text says it landed, the branch is gone, and squash/land ancestry
                    # cannot be proven from here. A claim is not evidence.
                    blockers.append(
                        _blocker(
                            "LAND_NOT_VERIFIED",
                            f"the report claims a landing but HEAD is not an ancestor of "
                            f"origin/main and branch {current_branch!r} no longer exists "
                            "(squash merge or a false claim — verify by hand)",
                        )
                    )
            if int(evidence.get("dirty_count") or 0) > 0:
                blockers.append(
                    _blocker(
                        "UNCOMMITTED_WORK",
                        f"{evidence['dirty_count']} uncommitted file(s) in the session's worktree",
                    )
                )
            leftovers = worktree_leftovers(
                str(evidence.get("repo_root") or ""), str(evidence.get("branch") or "")
            )
            if leftovers and evidence.get("head_on_origin_main") is not True:
                blockers.append(
                    _blocker("WORKTREE_LEFT_BEHIND", f"worktree still exists at {leftovers[0]}")
                )

    verdict = SAFE if not blockers else BLOCKED
    if verdict == SAFE:
        statement = (
            f"{STATEMENT_SAFE} — session {_short(session_id)}"
            + (f" ({title!r})" if title else "")
            + " is idle and closed itself with SESSION CLOSED"
            + (
                ", and its HEAD is on origin/main"
                if evidence.get("head_on_origin_main") is True
                else ""
            )
            + "."
        )
    else:
        codes = ", ".join(b["code"] for b in blockers)
        statement = (
            f"{STATEMENT_BLOCKED} — session {_short(session_id)}"
            + (f" ({title!r})" if title else "")
            + f": {codes}."
        )

    reviewed_at = utcnow()
    summary = summarize(
        title=title,
        about=about,
        last_text=last_text,
        verdict=verdict,
        blockers=blockers,
        closed=closed,
    )
    return {
        "session_id": session_id,
        "title": title,
        "verdict": verdict,
        "statement": statement,
        "blockers": blockers,
        "blocker_codes": [b["code"] for b in blockers],
        "evidence": evidence,
        "summary": summary,
        "card": card_markdown(summary, session_id=session_id, reviewed_at=reviewed_at),
        "scope": {
            "checks": [
                "live process idle",
                "the session ended with SESSION CLOSED",
                "HEAD ancestry vs origin/main",
                "session worktree clean",
                "worktree leftovers",
            ],
            "quality_checked": bool(quality_checked),
            "note": "verdict covers session closure, not a fresh full test run",
        },
        "reviewed_at": reviewed_at,
    }


def is_pending(review: dict[str, Any]) -> bool:
    """True when the blockers say 'keep working', false when something real is left behind."""
    codes = set(review.get("blocker_codes") or review.get("blockers") or [])
    return bool(codes) and codes.issubset(PENDING_BLOCKERS)


def summary_line(review: dict[str, Any]) -> str:
    mark = "✓" if review.get("verdict") == SAFE else "✗"
    return f"{mark} {review.get('statement', '')}"


#: The review card is deliberately short: a magazine page, not a report dump.
MAX_BULLETS = 6
MAX_BULLET_CHARS = 150

_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.+?)\s*$")
_NOISE_RE = re.compile(
    r"^(?:thinking|read |write |edit |bash|running|verified|done|ok)\b", re.IGNORECASE
)


def _clean_line(text: str) -> str:
    line = re.sub(r"`{1,3}", "", text or "")
    line = re.sub(r"^#+\s*", "", line)  # markdown headings
    line = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
    line = re.sub(r"\[(.+?)\]\([^)]*\)", r"\1", line)
    line = re.sub(r"\s+", " ", line).strip(" -•\t…")
    line = re.sub(r"(?:\.\.\.|…)$", "", line).strip()
    return line


_TOOL_PASTE_RE = re.compile(
    r"(you have access to|available tools|tool instructions|mcp__|<system|<pasted)",
    re.IGNORECASE,
)


def _extract_bullets(text: str) -> list[str]:
    """Short delivery bullets from a close-out report (deduped, noise dropped)."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in (text or "").splitlines():
        match = _BULLET_RE.match(raw)
        if not match:
            continue
        line = _clean_line(match.group(1))
        if CLOSE_MARKER_RE.search(line):
            continue  # the marker is the contract, not a delivery bullet
        if len(line) < 8 or len(line) > MAX_BULLET_CHARS or _NOISE_RE.match(line):
            continue
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(line)
        if len(out) >= MAX_BULLETS:
            break
    return out


def _extract_marker(text: str, markers: tuple[str, ...]) -> str:
    """The value after a known label (``Verified: …``) or the line right after it."""
    lines = [_clean_line(line) for line in (text or "").splitlines()]
    for index, line in enumerate(lines):
        lowered = line.lower()
        for marker in markers:
            if lowered.startswith(marker):
                value = line[len(marker):].lstrip(" :—-·").strip()
                if value:
                    return value[:160]
                if index + 1 < len(lines):
                    return lines[index + 1][:160]
    return ""


CLOSE_OUT_RE = re.compile(r"^\s*(?:#+\s*)?close[\s-]?out\b", re.IGNORECASE)


def parse_close_out(text: str) -> dict[str, Any]:
    """The close-out card the session itself wrote at the end of its reply.

    The contract asks every session to end with::

        ### Close-out
        **<headline>** — <one line about this session>
        Delivered:
        - <what shipped>
        Verified: <the check that proved it>
        Remaining: none
        SESSION CLOSED

    The marker must stay the last line; this parser reads only that block so the Review card
    is the session's own words, not a synthesis that could invent work it never reported.
    """
    lines = [line.rstrip() for line in (text or "").splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    from navig_agentctl.close_marker import CLOSE_MARKER

    if lines and lines[-1].strip().strip("`*_ ").strip() == CLOSE_MARKER:
        lines.pop()
    start = next(
        (index for index, line in enumerate(lines) if CLOSE_OUT_RE.match(line)), -1
    )
    if start < 0:
        return {}
    parsed: dict[str, Any] = {
        "headline": "",
        "about": "",
        "bullets": [],
        "verified": "",
        "remaining": "",
    }
    mode = ""
    for raw in lines[start + 1:]:
        line = raw.strip()
        if not line:
            continue
        lowered = line.lower()
        if re.match(r"^(delivered|what shipped|deliverables)\s*:?\s*$", lowered):
            mode = "bullets"
            continue
        if lowered.startswith("verified"):
            mode = ""
            parsed["verified"] = _clean_line(line.split(":", 1)[1] if ":" in line else line[8:])[:160]
            continue
        if lowered.startswith("remaining"):
            mode = ""
            parsed["remaining"] = _clean_line(line.split(":", 1)[1] if ":" in line else line[9:])[:160]
            continue
        if mode == "bullets" and re.match(r"^[-*•]\s+", line):
            parsed["bullets"].append(_clean_line(re.sub(r"^[-*•]\s+", "", line))[:200])
            continue
        if not parsed["headline"]:
            clean = _clean_line(re.sub(r"\*\*", "", line))
            parts = re.split(r"\s+[—–-]\s+", clean, maxsplit=1)
            parsed["headline"] = parts[0].strip()[:120]
            if len(parts) > 1:
                parsed["about"] = parts[1].strip()[:220]
        elif not parsed["about"]:
            parsed["about"] = _clean_line(line)[:220]
    parsed["bullets"] = [bullet for bullet in parsed["bullets"] if bullet][:MAX_BULLETS]

    # A placeholder echo is not a card. The owner requires the session's own words, so an
    # incomplete block fails NO_CLOSE_OUT_CARD instead of producing an empty magazine page.
    placeholder = re.compile(r"^<.*>$")

    def usable(value: object) -> bool:
        text = _clean_line(str(value or ""))
        return bool(text) and not placeholder.match(text) and text.lower() not in (
            "todo",
            "tbd",
            "none given",
            "n a",
        )

    parsed["bullets"] = [bullet for bullet in parsed["bullets"] if usable(bullet)]
    if not (
        usable(parsed["headline"])
        and usable(parsed["verified"])
        and usable(parsed["remaining"])
        and parsed["bullets"]
    ):
        return {}
    return parsed


def summarize(
    *,
    title: str,
    about: str,
    last_text: str,
    verdict: str,
    blockers: list[dict[str, str]],
    closed: bool = False,
) -> dict[str, Any]:
    """A short, human card: what the session was about and what it delivered.

    Deterministic extraction from the session's own close-out report — no extra model call,
    so the card cannot invent work that the session did not report.
    """
    headline = _clean_line(title) or _clean_line(about) or "Session"
    if len(headline) > 90:
        headline = headline[:87].rstrip() + "…"
    about_line = _clean_line(about) or headline
    if _TOOL_PASTE_RE.search(about_line):
        about_line = headline  # a pasted tool/system block is not "what this session was about"
    first_sentence = re.split(r"(?<=[.!?])\s+", about_line)[0]
    if 24 <= len(first_sentence) <= 200:
        about_line = first_sentence
    if len(about_line) < 12:
        about_line = headline  # "continue" is not a topic line
    if len(about_line) > 220:
        about_line = about_line[:217].rstrip() + "…"
    # The card's headline is the session's name (identity) and its about line is what the
    # session was asked to do; only the delivered/verified/remaining fields come from the
    # close-out card the session wrote itself.
    written = parse_close_out(last_text)
    bullets = _extract_bullets(last_text)
    if written.get("bullets"):
        bullets = list(written["bullets"])
    if not bullets:
        # No list: take the first short sentences of the report as the delivery summary.
        prose = _clean_line(last_text)
        bullets = [part.strip() for part in re.split(r"(?<=[.!?])\s+", prose) if 20 <= len(part) <= 160][:3]
    verified = (
        str(written.get("verified") or "")
        or _extract_marker(
            last_text, ("verified:", "verification:", "tests:", "checks:", "gate:")
        )
    )
    remaining = (
        str(written.get("remaining") or "")
        or _extract_marker(
            last_text, ("remaining:", "what remains:", "not changed:", "blocked:", "left:")
        )
    )
    return {
        "headline": headline,
        "about": about_line,
        "bullets": bullets,
        "verified": verified,
        "remaining": remaining,
        "closed": bool(closed),
        "verdict": verdict,
        "blocker_codes": [b.get("code", "") for b in blockers],
    }


def card_markdown(summary: dict[str, Any], *, session_id: str, reviewed_at: str = "") -> str:
    """The magazine page shown in the Review column (and printed by the CLI)."""
    safe = summary.get("verdict") == SAFE
    mark = "✅" if safe else "⛔"
    verdict_line = (
        "SESSION CAN BE CLOSED SAFELY" if safe else "SESSION CANNOT BE CLOSED SAFELY — needs a look"
    )
    lines = [
        f"# {mark} {verdict_line}",
        "",
        f"## {summary.get('headline', 'Session')}",
        "",
        f"> {summary.get('about', '')}",
        "",
    ]
    bullets = summary.get("bullets") or []
    if bullets:
        lines.append("### Delivered")
        lines.extend(f"- {bullet}" for bullet in bullets)
        lines.append("")
    if summary.get("verified"):
        lines.append(f"**Verified** · {summary['verified']}")
        lines.append("")
    if summary.get("remaining"):
        lines.append(f"**Remaining** · {summary['remaining']}")
        lines.append("")
    if summary.get("closed"):
        lines.append("**Close-out** · the session ended with `SESSION CLOSED`")
        lines.append("")
    elif not safe:
        lines.append("**Waiting for** · the session's own `SESSION CLOSED` marker")
        lines.append("")
    if not safe and summary.get("blocker_codes"):
        lines.append(f"**Blockers** · {', '.join(summary['blocker_codes'])}")
        lines.append("")
    lines.append("---")
    lines.append(
        f"<sub>`{session_id[:8] or 'unresolved'}` · reviewed {reviewed_at or utcnow()} · "
        "closure checked, not a fresh test audit</sub>"
    )
    lines.append("")
    return "\n".join(lines)
