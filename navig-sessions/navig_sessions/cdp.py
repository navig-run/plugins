"""Finish the Claude Code sessions that are open in VS Code — over CDP, one at a time.

The Claude Code extension renders each open session as a webview iframe inside the VS Code
workbench. With VS Code started with ``--remote-debugging-port`` those iframes are reachable through
the workbench page: a session can be read (is it working? what was the last thing it said?) and
nudged with exactly one finishing prompt.

Safety rules, enforced here rather than remembered:
* a session that is **working** is skipped, never interrupted;
* one session at a time, and the run stops after ``limit``;
* ``dry_run`` reports what would be sent without typing anything.
"""

from __future__ import annotations

import re
import time
from typing import Any

WORKING = re.compile(r"thinking|working|esc to interrupt|running|В работе|думает", re.I)

FINISH = """Finish this task end-to-end.

Session: {title}
Where it stopped: {last}

Rules: do not ask clarifying questions — decide with the best judgement and the context already in
this session; follow the repo's own workflow; verify with the smallest check that proves the work;
then reply with a short report: what you did, what is verified, what remains."""


class SessionError(RuntimeError):
    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


def title_from(text: str) -> str:
    """The session title is the text before the transcript starts."""
    head = (text or "").split(" You: ")[0].strip()
    return (head[:100] or text[:90]).strip()


def is_working(text: str) -> bool:
    return bool(WORKING.search((text or "")[:4000]))


def compose_prompt(title: str, last: str) -> str:
    return FINISH.format(title=title, last=last)


def read_frame(frame) -> dict[str, Any]:
    try:
        text = frame.evaluate(
            "() => (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim()")
    except Exception as exc:  # noqa: BLE001 - a closed frame is not a failure of the run
        return {"ok": False, "error": str(exc).splitlines()[0][:160]}
    if not text:
        return {"ok": False, "error": "session not loaded yet"}
    return {"ok": True, "title": title_from(text), "working": is_working(text),
            "last": text[-260:], "chars": len(text)}


def find_input(frame) -> bool:
    """Focus the composer in this session, if it is rendered."""
    try:
        return bool(frame.evaluate(r"""() => {
          const candidates = [...document.querySelectorAll('textarea,[contenteditable="true"]')]
            .filter((el) => el.getBoundingClientRect().width > 0);
          if (!candidates.length) return false;
          candidates[candidates.length - 1].focus();
          return true;
        }"""))
    except Exception:  # noqa: BLE001
        return False


def attach(cdp: str = "http://127.0.0.1:9411"):
    """Return (playwright, page) for the VS Code workbench page; the browser is left open."""
    from playwright.sync_api import sync_playwright  # noqa: PLC0415 - optional transport

    try:
        playwright = sync_playwright().start()
        browser = playwright.chromium.connect_over_cdp(cdp)
    except Exception as exc:  # noqa: BLE001
        raise SessionError(
            f"could not attach to VS Code at {cdp}: {str(exc)[:160]}",
            'start it with --remote-debugging-port=9411 and reopen the Claude Code tabs') from None
    for context in browser.contexts:
        for page in context.pages:
            if "workbench" in (page.url or ""):
                return playwright, page
    playwright.stop()
    raise SessionError("no VS Code workbench page on that CDP endpoint",
                       "open VS Code with the Claude Code extension installed")


def claude_frames(page) -> list[Any]:
    return [frame for frame in page.frames if "claude-code" in (frame.url or "")]


def finish(*, cdp: str = "http://127.0.0.1:9411", limit: int = 5, dry_run: bool = False,
           wait: float = 45.0) -> dict[str, Any]:
    """Read every mounted session; finish up to ``limit`` idle ones."""
    playwright, page = attach(cdp)
    report: dict[str, Any] = {"ok": True, "cdp": cdp, "dry_run": dry_run, "sessions": []}
    try:
        frames = claude_frames(page)
        report["mounted"] = len(frames)
        finished = 0
        for frame in frames:
            info = read_frame(frame)
            if not info.get("ok") or info.get("chars", 0) < 200:
                report["sessions"].append({"skipped": "not loaded"})
                continue
            if info["working"]:
                report["sessions"].append({"skipped": "working", "title": info["title"]})
                continue
            prompt = compose_prompt(info["title"], info["last"])
            entry: dict[str, Any] = {"title": info["title"], "chars": info["chars"]}
            if dry_run:
                entry.update({"dry_run": True, "prompt_chars": len(prompt)})
                report["sessions"].append(entry)
                finished += 1
                if finished >= limit:
                    break
                continue
            if not find_input(frame):
                entry.update({"skipped": "no composer"})
                report["sessions"].append(entry)
                continue
            page.keyboard.insert_text(prompt)
            time.sleep(0.4)
            page.keyboard.press("Enter")
            entry["sent"] = True
            after = read_frame(frame)
            entry["answer_started"] = bool(
                after.get("ok") and (after.get("working") or after.get("last") != info["last"]))
            report["sessions"].append(entry)
            finished += 1
            if finished >= limit:
                break
        report["finished"] = finished
        return report
    finally:
        playwright.stop()
