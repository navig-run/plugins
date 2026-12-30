"""`/testing` — the vacation control centre: the tester directory as Telegram cards.

Everything here is built on the core card framework (``navig.telegram.cards``), so
Back, Close, text replies and per-press authorisation come from the machinery every
other card already uses. No screen formats its own Markdown: the framework renders
text, so a tester's nickname cannot break a card or inject markup.

Routes (the ``key`` of a ``cd:tc:`` press)::

    root                overview: campaigns, approvals waiting, blockers
    tl:<filter>:<page>  tester list, filtered and paginated
    t:<tester_id>       one person: memberships, verification, change trail
    c:<project>         one campaign: state counts, the floor, and its blockers
    app:<page>          people waiting to be let in
    act:<page>          recent state changes and inbound messages
    rep:0               the daily report
    set:0 / cfg:<x>     vacation settings, and the switches that change them
    ta:<page>           posts waiting for the owner's word
    ap:<draft_id>       one approval: the exact words, then Send / Reject
    m:<message_id>      one drafted reply to an inbound message: Send / Skip
    md:<id>:<tag>       send that reply (tag: the words the card showed)
    mr:<message_id>     skip it and hand the thread to the owner
    v:<member_id>       record the owner's manual opt-in attestation
    s:<tester_id>       suppress (opt out) this person everywhere

Two invariants:

* **Every screen states when it was last synchronised.** A stale card that looks
  fresh is worse than no card at all.
* **Verified and reported never look alike.** A self-reported opt-in renders
  ``reported``; only verified values may say ``verified``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from navig.telegram.cards import DETAIL, CardButton, Screen, encode, result_screen

from . import telegram_outreach as outreach
from . import testers as directory
from . import vacation, vacation_send

PREFIX = "tc"
MODULE = "distribution"
PAGE_SIZE = 6

#: Filters the operator may ask for, mapped onto directory queries.
FILTERS: dict[str, dict[str, Any]] = {
    "all": {},
    "android": {"platform": "android"},
    "ios": {"platform": "ios"},
    "gaze": {"project_id": "gaze"},
    "schema": {"project_id": "schema"},
    "pending": {"state": "applicant"},
    "active": {"state": "active"},
    "completed": {"state": "completed"},
    "blocked": {"state": "blocked"},
    "opted_out": {"suppressed": True},
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _when(value: Any) -> str:
    """A timestamp a person can read: ``2026-10-27 15:17``, not ``2026-10-27T15:1…``."""
    raw = str(value or "").strip()
    if not raw:
        return "never"
    try:
        from datetime import datetime

        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return moment.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return raw[:16]


def _clean(value: Any, limit: int = 220) -> str:
    """Card-safe text: no control characters, no runaway lines, no fake markup."""
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _btn(text: str, route: str) -> CardButton:
    """A button whose press carries *route* — the only thing it can say."""
    return CardButton(text, action="open", callback_data=encode(PREFIX, "open", route))


def _row(*buttons: CardButton) -> tuple[CardButton, ...]:
    return tuple(buttons)


def _state(member: dict[str, Any]) -> str:
    return str(member.get("state") or "applicant").replace("_", " ")


def _grade(value: Any) -> str:
    text = str(value or "unknown")
    return "verified" if text == "verified" else ("reported" if text == "self_reported" else text)


# ── overview ────────────────────────────────────────────────────────────────

def _campaign_line(counts: dict[str, Any], project: str) -> str:
    bucket = counts["by_project"].get(project) or {}
    if not bucket:
        return f"{project.upper()}: no testers yet"
    return f"{project.upper()}: " + " · ".join(f"{platform} {total}"
                                               for platform, total in sorted(bucket.items()))


#: The platforms each campaign actually ships on. SCHEMA has no iOS app in App Store
#: Connect (checked 2026-10-27), so claiming an Apple floor for it would be a fiction.
CAMPAIGN_PLATFORMS: tuple[tuple[str, str, int], ...] = (
    ("gaze", "android", 12),
    ("gaze", "ios", 12),
    ("schema", "android", 12),
)


def _verification_lines() -> list[str]:
    """Where each campaign stands against its platform floor, from real readings."""
    from . import verify as roster_verification  # noqa: PLC0415 — keeps the card cheap

    lines: list[str] = []
    for project, platform, required in CAMPAIGN_PLATFORMS:
        try:
            streak = roster_verification.continuity(platform, project_id=project, required=required)
        except Exception as exc:  # noqa: BLE001 — a broken reading must not hide the card
            lines.append(f"{project.upper()} {platform}: verification unavailable ({type(exc).__name__})")
            continue
        if streak["readings"] == 0:
            lines.append(f"{project.upper()} {platform}: no roster read yet — nothing verified")
            continue
        floor = "floor met" if streak["floor_met"] else f"floor not met ({streak['people']}/{required})"
        lines.append(f"{project.upper()} {platform}: {streak['people']} opted in · {floor} · "
                     f"{streak['days']}d from {_when(streak['continuous_since'])}")
    return lines


def overview_screen() -> Screen:
    """What the owner needs on waking: every campaign, and what is waiting on them."""
    counts = directory.directory_counts()
    queue = _queue()   # campaign posts AND drafted replies: one number, not two
    drafts = outreach.list_drafts(state="sent_for_review")
    blockers = directory.list_testers(state="blocked")

    body = [
        _campaign_line(counts, "gaze"),
        _campaign_line(counts, "schema"),
        "",
        f"Testers: {counts['testers']} · opted out: {counts['suppressed']}",
        f"Approvals waiting: {len(queue)}",
        f"Needs owner: {len(vacation.pending_owner(limit=200))}",
        f"Blockers: {len(blockers)}",
    ]
    if drafts:
        body.append(f"Oldest approval: {_when(drafts[0].get('created_at'))}")
    body += ["", *_verification_lines()]
    body += ["", f"Last sync: {_now()}"]

    rows = (
        _row(_btn("👥 Testers", "tl:all:0"), _btn("🤖 Android", "tl:android:0"),
             _btn("🍏 Apple", "tl:ios:0")),
        _row(_btn("✅ Approvals", "ta:0"), _btn("⛔ Blockers", "tl:blocked:0")),
        _row(_btn("🆕 Applicants", "app:0"), _btn("📈 Activity", "act:0")),
        _row(_btn("🧾 Daily report", "rep:0"), _btn("🏖 Vacation", "set:0")),
        _row(_btn("🧑‍⚖️ Needs owner", "own:0")),
        _row(_btn("📦 GAZE", "c:gaze"), _btn("📦 SCHEMA", "c:schema")),
        _row(_btn("🔄 Refresh", "root")),
    )
    return Screen(title="🧪 Testing centre", body="\n".join(body), kind=DETAIL, rows=rows)


# ── campaign, applicants, activity, report, settings ───────────────────────

def campaign_screen(project: str) -> Screen:
    """One product: who is where, what the floor says, and what is blocking."""
    project = (project or "gaze").strip().lower()
    counts = directory.directory_counts()
    rows_here = directory.list_testers(project_id=project, limit=200)
    by_state: dict[str, int] = {}
    for row in rows_here:
        for member in row.get("memberships") or []:
            state = str(member.get("state") or "unknown")
            by_state[state] = by_state.get(state, 0) + 1
    platform = "android"  # SCHEMA has no iOS app; GAZE owns the Apple side
    lines = [
        _campaign_line(counts, project),
        "",
        " · ".join(f"{state}: {n}" for state, n in sorted(by_state.items())) or "nobody enrolled yet",
        "",
        *_verification_lines_for(project, platform),
    ]
    blocked = [row for row in rows_here if str(row.get("state")) == "blocked"]
    if blocked:
        lines.append(f"Blocked: {', '.join(_name(row) for row in blocked[:5])}")
    lines += ["", f"Last sync: {_now()}"]
    rows = (
        _row(_btn("👥 Testers here", f"tl:{project}:0"), _btn("🆕 Applicants", "app:0")),
        _row(_btn("✅ Approvals", "ta:0"), _btn("⬅ Overview", "root")),
    )
    return Screen(title=f"📦 {project.upper()}", body="\n".join(lines), kind=DETAIL, rows=rows)


def _verification_lines_for(project: str, platform: str) -> list[str]:
    from . import verify as roster_verification  # noqa: PLC0415

    try:
        streak = roster_verification.continuity(platform, project_id=project, required=12)
    except Exception as exc:  # noqa: BLE001
        return [f"verification unavailable ({type(exc).__name__})"]
    if streak["readings"] == 0:
        return ["no roster read yet — nothing verified"]
    floor = "floor met" if streak["floor_met"] else f"floor not met ({streak['people']}/12)"
    return [f"{streak['people']} opted in · {floor} · {streak['days']}d from "
            f"{_when(streak['continuous_since'])} · {streak.get('kind', 'roster')} reading"]


def applicants_screen(page_spec: str = "0") -> Screen:
    """People who want in and are not in yet — the queue that recruiting fills."""
    rows_all = [row for row in directory.list_testers(limit=300)
                if any(str(m.get("state")) in {"applicant", "validated"}
                       for m in row.get("memberships") or [])]
    page = int(page_spec) if str(page_spec).isdigit() else 0
    pages = max(1, (len(rows_all) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages - 1)
    window = rows_all[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    lines = [f"{len(rows_all)} applicant(s) · page {page + 1}/{pages}", ""]
    for row in window:
        member = next((m for m in row.get("memberships") or []
                       if str(m.get("state")) in {"applicant", "validated"}), {})
        lines.append(f"• {_name(row)} · {_clean(member.get('project_id'), 12)}/"
                     f"{_clean(member.get('platform'), 8)} · {_state(member)} · "
                     f"opt-in {_grade(member.get('optin_state'))}")
    if not window:
        lines.append("Nobody is waiting to be let in.")
    lines += ["", "A validated applicant still needs an invitation and a Play opt-in.",
              f"Last sync: {_now()}"]
    rows: list[tuple[CardButton, ...]] = []
    for start in (0, 3):
        chunk = window[start:start + 3]
        if chunk:
            rows.append(_row(*[_btn(f"👤 {_clean(_name(r), 16)}", f"t:{r['id']}") for r in chunk]))
    nav = []
    if page > 0:
        nav.append(_btn("◀ Prev", f"app:{page - 1}"))
    if page + 1 < pages:
        nav.append(_btn("Next ▶", f"app:{page + 1}"))
    if nav:
        rows.append(_row(*nav))
    rows.append(_row(_btn("⬅ Overview", "root"), _btn("🔄 Refresh", f"app:{page}")))
    return Screen(title="🆕 Applicants", body="\n".join(lines), kind=DETAIL, rows=tuple(rows))


def activity_screen(page_spec: str = "0") -> Screen:
    """What changed recently, newest first — state changes and inbound messages."""
    page = int(page_spec) if str(page_spec).isdigit() else 0
    events: list[str] = []
    try:
        from .store import get_store

        rows = get_store()._read_all(
            "SELECT tester_id, kind, from_value, to_value, source, at FROM tester_events "
            "ORDER BY at DESC LIMIT 40")
        for row in rows:
            events.append(f"• {_when(row['at'])} {_clean(row['kind'], 22)} "
                          f"{_clean(row['from_value'], 12)}→{_clean(row['to_value'], 12)} "
                          f"({_clean(row['source'], 24)})")
    except Exception as exc:  # noqa: BLE001
        events.append(f"tester trail unavailable ({type(exc).__name__})")
    try:
        for row in vacation.inbox(limit=5):
            events.insert(0, f"• {_when(row['received_at'])} message from "
                             f"{_clean(row['sender'] or row['chat_id'], 24)} · {row['intent']}")
    except Exception:  # noqa: BLE001
        pass
    pages = max(1, (len(events) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages - 1)
    window = events[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    body = [f"page {page + 1}/{pages}", ""] + (window or ["nothing recorded yet"])
    body += ["", f"Last sync: {_now()}"]
    rows: list[tuple[CardButton, ...]] = []
    nav = []
    if page > 0:
        nav.append(_btn("◀ Prev", f"act:{page - 1}"))
    if page + 1 < pages:
        nav.append(_btn("Next ▶", f"act:{page + 1}"))
    if nav:
        rows.append(_row(*nav))
    rows.append(_row(_btn("⬅ Overview", "root"), _btn("🔄 Refresh", f"act:{page}")))
    return Screen(title="📈 Activity", body="\n".join(body), kind=DETAIL, rows=tuple(rows))


def report_screen(day_spec: str = "0") -> Screen:
    """The daily report: what came in, what is waiting, and where each floor stands."""
    report = vacation.digest()
    usage = report["usage"]
    lines = [
        f"{report['day']} · received {report['received']} · pending {report['pending_owner']}",
        f"answered {usage['sent']}/{usage['cap']}"
        f"{' · quiet hours now' if usage.get('quiet') else ''}",
        "",
        *_verification_lines(),
        "",
    ]
    if report["by_intent"]:
        lines.append("By intent: " + ", ".join(f"{intent} {count}"
                                               for intent, count in report["by_intent"].items()))
    else:
        lines.append("No message arrived today.")
    lines += ["", "Nothing reaches a tester without your press.", f"Last sync: {_now()}"]
    rows = (_row(_btn("✅ Approvals", "ta:0"), _btn("👥 Testers", "tl:all:0")),
            _row(_btn("🏖 Vacation", "set:0"), _btn("⬅ Overview", "root")))
    return Screen(title="🧾 Daily report", body="\n".join(lines), kind=DETAIL, rows=rows)


def needs_owner_screen(page_spec: str = "0") -> Screen:
    """The messages nothing canned can answer: shown, not silently dropped."""
    rows_all = vacation.pending_owner(limit=200)
    page = int(page_spec) if str(page_spec).isdigit() else 0
    pages = max(1, (len(rows_all) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages - 1)
    window = rows_all[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    lines = [f"{len(rows_all)} message(s) need a person · page {page + 1}/{pages}", ""]
    for row in window:
        lines.append(f"• {_clean(row.get('sender') or row.get('chat_id'), 24)} · "
                     f"{row.get('intent')} · {_when(row.get('received_at'))}")
        lines.append(f"   {_clean(row.get('text'), 160)}")
    if not window:
        lines.append("Nothing is waiting for a human.")
    lines += ["", f"Last sync: {_now()}"]
    rows: list[tuple[CardButton, ...]] = []
    nav = []
    if page > 0:
        nav.append(_btn("◀ Prev", f"own:{page - 1}"))
    if page + 1 < pages:
        nav.append(_btn("Next ▶", f"own:{page + 1}"))
    if nav:
        rows.append(_row(*nav))
    for start in (0, 3):
        chunk = window[start:start + 3]
        if chunk:
            rows.append(_row(*[_btn(f"✍️ {_clean(r.get('sender') or r.get('chat_id'), 16)}",
                                    f"m:{r['id']}") for r in chunk]))
    rows.append(_row(_btn("⬅ Overview", "root"), _btn("🔄 Refresh", f"own:{page}")))
    return Screen(title="🧑‍⚖️ Needs a person", body="\n".join(lines), kind=DETAIL, rows=tuple(rows))


def settings_screen(payload: str = "0") -> Screen:
    """Vacation settings, stated plainly; the only switches are on/off and the cap."""
    cfg = vacation.config()
    quiet = cfg.get("quiet_hours") or {}
    usage = vacation.usage()
    lines = [
        f"Vacation mode: {'ON' if cfg['enabled'] else 'OFF'}",
        f"Quiet hours: {quiet.get('start')}–{quiet.get('end')} ({quiet.get('timezone')})",
        f"Daily cap: {cfg['daily_cap']} · used today {usage['sent']} · remaining {usage['remaining']}",
        f"Digest at: {cfg['digest_at']}",
        "",
        "Turning it off stops drafting; messages already stored stay stored.",
        f"Last sync: {_now()}",
    ]
    toggle = "⏸ Turn off" if cfg["enabled"] else "▶️ Turn on"
    rows = (
        _row(_btn(toggle, "cfg:toggle"), _btn("🔁 Cap", "cfg:cap")),
        _row(_btn("🌙 Quiet", "cfg:quiet"), _btn("🧾 Report", "rep:0")),
        _row(_btn("⬅ Overview", "root"), _btn("🔄 Refresh", "set:0")),
    )
    return Screen(title="🏖 Vacation settings", body="\n".join(lines), kind=DETAIL, rows=rows)


def _settings_action(action: str) -> Screen:
    cfg = vacation.config()
    if action == "toggle":
        vacation.save_config(enabled=not cfg["enabled"])
    elif action == "cap":
        upcoming = 10 if int(cfg["daily_cap"]) >= 20 else int(cfg["daily_cap"]) + 5
        vacation.save_config(daily_cap=upcoming)
    elif action == "quiet":
        quiet = cfg.get("quiet_hours") or {}
        flip = "07:00" if str(quiet.get("start")) == "23:00" else "23:00"
        vacation.save_config(quiet_start=flip)
    return settings_screen()


# ── tester list ─────────────────────────────────────────────────────────────

def _name(row: dict[str, Any]) -> str:
    return _clean(row.get("display_name") or row.get("username") or row.get("id"), 40)


def testers_screen(spec: str) -> Screen:
    """One page of the directory for a filter: ``all``, ``ios``, ``gaze``, ``opted_out``…"""
    parts = str(spec or "all:0").split(":")
    name = parts[0] if parts[0] in FILTERS else "all"
    page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0

    found = directory.list_testers(**FILTERS[name])
    pages = max(1, (len(found) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages - 1)
    window = found[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]

    lines = []
    for tester in window:
        members = " · ".join(f"{m['project_id']}/{m['platform']} {_state(m)}"
                             for m in tester.get("memberships") or [])
        flag = " ⛔ opted out" if tester.get("suppressed") else ""
        lines.append(f"• {_name(tester)} — {_clean(members or 'no campaign yet', 90)}{flag}")
    if not lines:
        lines.append("Nothing in this view yet.")

    body = [f"Filter: {name} · {len(found)} tester(s) · page {page + 1}/{pages}", "",
            *lines, "", "Verified means evidence. Reported means they said so.",
            f"Last sync: {_now()}"]

    keypad: list[tuple[CardButton, ...]] = []
    for start in (0, 3):
        chunk = [t for t in window[start:start + 3]]
        if chunk:
            keypad.append(_row(*[_btn(_clean(t.get("display_name") or t.get("username")
                                           or t["id"], 18), f"t:{t['id']}") for t in chunk]))
    nav = []
    if page > 0:
        nav.append(_btn("◀ Prev", f"tl:{name}:{page - 1}"))
    if page + 1 < pages:
        nav.append(_btn("Next ▶", f"tl:{name}:{page + 1}"))
    if nav:
        keypad.append(_row(*nav))
    keypad.append(_row(_btn("⬅ Overview", "root"), _btn("🔄 Refresh", f"tl:{name}:{page}")))
    return Screen(title=f"👥 Testers · {name}", body="\n".join(body), kind=DETAIL, rows=tuple(keypad))


# ── tester detail ───────────────────────────────────────────────────────────

def tester_screen(tester_id: str) -> Screen:
    """One person: every membership, what is verified, and why it changed."""
    try:
        detail = directory.tester_detail(tester_id)
    except directory.TesterError:
        return result_screen("Tester not found", f"No tester {_clean(tester_id, 40)} in the directory.")

    lines = [
        f"Telegram: {_clean(detail.get('telegram_id') or '—', 24)} · "
        f"@{_clean(detail.get('username') or '—', 32)}",
        f"Language: {_clean(detail.get('language') or 'unknown', 16)}",
    ]
    if detail.get("suppressed"):
        lines.append(f"⛔ Opted out ({_clean(detail.get('suppress_scope'), 16)}): "
                     f"{_clean(detail.get('suppress_reason') or 'no reason recorded', 80)}")
    for member in detail["memberships"]:
        lines += ["", f"📱 {member['project_id']}/{member['platform']} · {_state(member)}",
                  f"   invitation {member['invitation_state']} · opt-in {_grade(member.get('optin_state'))}"
                  f" · install {_grade(member.get('install_state'))}"]
        if member.get("verified_at"):
            lines.append(f"   ✅ verified {_when(member['verified_at'])} by "
                         f"{_clean(member.get('verified_by') or 'unknown', 40)}")
        elif str(member.get("optin_state")) == "self_reported":
            lines.append("   o self-reported — nobody has checked this yet")
        if member.get("invited_at"):
            lines.append(f"   invitation sent {_when(member['invited_at'])}")
        if member.get("blocking_issue"):
            lines.append(f"   ⚠ {_clean(member['blocking_issue'], 90)}")
    if detail["events"]:
        lines += ["", "Last changes:"]
        for event in detail["events"][:5]:
            moved = (f"{event['from_value']} → {event['to_value']}"
                     if event["from_value"] else event["to_value"])
            evidence = event.get("evidence") or {}
            proof = ""
            if isinstance(evidence, dict) and evidence:
                if evidence.get("roster"):
                    proof = f" · from {_clean(evidence['roster'], 40)}"
                elif evidence.get("verified"):
                    proof = " · owner confirmed"
                elif evidence.get("source"):
                    proof = f" · {_clean(evidence['source'], 40)}"
            lines.append(f"· {_when(event['at'])} {_clean(event['kind'], 28)} "
                         f"{_clean(moved, 30)}{proof}")
    lines += ["", f"Last sync: {_now()}"]

    rows: list[tuple[CardButton, ...]] = []
    member = (detail["memberships"] or [None])[0]
    if member:
        rows.append(_row(_btn("✅ Mark verified", f"v:{member['id']}"),
                         _btn("⛔ Suppress", f"s:{detail['id']}")))
    rows.append(_row(_btn("⬅ Testers", "tl:all:0"), _btn("🔄 Refresh", f"t:{detail['id']}")))
    return Screen(title=f"👤 {_name(detail)}", body="\n".join(lines), kind=DETAIL, rows=tuple(rows))


# ── approvals ───────────────────────────────────────────────────────────────

def _target_label(draft: dict[str, Any]) -> str:
    try:
        config = outreach.load_config()
        target = outreach.find_target(config, str(draft.get("target_id") or "")) or {}
    except Exception:  # noqa: BLE001 — a missing config must not hide an approval
        target = {}
    return _clean(target.get("title") or target.get("target") or draft.get("target_id"), 60)


def _vacation_drafts() -> list[dict[str, Any]]:
    """Reply drafts waiting for the owner's word. A failure here hides nothing else."""
    try:
        return vacation.drafts(limit=50)
    except Exception:  # noqa: BLE001 — an unreadable intake must not blank the queue
        return []


def _queue() -> list[dict[str, Any]]:
    """One approval queue: campaign posts and vacation replies, in the order they came."""
    items: list[dict[str, Any]] = []
    for draft in outreach.list_drafts(state="sent_for_review"):
        items.append({"kind": "campaign", "id": draft.get("id"), "to": _target_label(draft),
                      "text": draft.get("body"), "route": f"ap:{draft.get('id')}"})
    for row in _vacation_drafts():
        items.append({"kind": "reply", "id": row.get("id"),
                      "to": row.get("sender") or row.get("chat_id"),
                      "text": row.get("draft_text") or "",
                      "route": f"m:{row.get('id')}"})
    return items


def approvals_screen(page_spec: str = "0") -> Screen:
    drafts = _queue()
    page = int(page_spec) if str(page_spec).isdigit() else 0
    pages = max(1, (len(drafts) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages - 1)
    window = drafts[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]

    lines = [f"{len(drafts)} message(s) waiting for your word · page {page + 1}/{pages}", ""]
    for item in window:
        lines.append(f"• {'↩' if item['kind'] == 'reply' else '📣'} {_clean(item['id'], 24)} → "
                     f"{_clean(item['to'], 40)}: {_clean(item['text'], 70)}")
    if not window:
        lines.append("Nothing waits for approval.")
    lines += ["", "Nothing is sent until you press Send.", f"Last sync: {_now()}"]

    rows: list[tuple[CardButton, ...]] = []
    for start in (0, 3):
        chunk = window[start:start + 3]
        if chunk:
            rows.append(_row(*[_btn(f"{'↩' if d['kind'] == 'reply' else '📝'} "
                                    f"{_clean(d['id'], 18)}", d["route"]) for d in chunk]))
    nav = []
    if page > 0:
        nav.append(_btn("◀ Prev", f"ta:{page - 1}"))
    if page + 1 < pages:
        nav.append(_btn("Next ▶", f"ta:{page + 1}"))
    if nav:
        rows.append(_row(*nav))
    rows.append(_row(_btn("⬅ Overview", "root"), _btn("🔄 Refresh", f"ta:{page}")))
    return Screen(title="✅ Pending approvals", body="\n".join(lines), kind=DETAIL, rows=tuple(rows))


def approval_screen(draft_id: str) -> Screen:
    """The exact words that would leave, and the two decisions that matter."""
    try:
        config = outreach.load_config()
    except Exception:  # noqa: BLE001
        config = {}
    draft = outreach.find_draft(config, draft_id)
    if not draft:
        if _find_vacation_draft(draft_id) or str(draft_id).startswith("msg_"):
            return reply_screen(draft_id)
        return result_screen("Approval is gone", f"Draft {_clean(draft_id, 40)} is no longer queued.")
    body = (
        f"To: {_target_label(draft)}\n"
        f"Draft: {_clean(draft.get('id'), 24)} · state {_clean(draft.get('state'), 24)}\n\n"
        f"{_clean(draft.get('body'), 1500)}\n\n"
        "One press sends exactly this text, once. Any edit needs a fresh approval.\n"
        f"Last sync: {_now()}"
    )
    rows = (_row(_btn("✅ Send", f"send:{draft_id}:{vacation_send.text_tag(draft.get('body'))}"), _btn("❌ Reject", f"rej:{draft_id}")),
            _row(_btn("⬅ Approvals", "ta:0")))
    return Screen(title=f"✍️ Approval · {_target_label(draft)}", body=body, kind=DETAIL, rows=rows)


def _intake(message_id: str) -> dict[str, Any] | None:
    """One intake row by id, in any state — a message needing a person has no draft."""
    try:
        from .store import get_store

        found = get_store()._read_one("SELECT * FROM intake_messages WHERE id = ?", (message_id,))
    except Exception:  # noqa: BLE001 — an unreadable row must not break the card
        return None
    return dict(found) if found is not None else None


def _find_vacation_draft(message_id: str) -> dict[str, Any] | None:
    for row in _vacation_drafts():
        if str(row.get("id")) == str(message_id):
            return row
    return None


def reply_screen(message_id: str) -> Screen:
    """A drafted answer to a real inbound message, with the words it will say.

    A message no rule fitted has no draft, so the card offers to take one: the owner
    types the answer here instead of having to go back to the chat window.
    """
    row = _find_vacation_draft(message_id) or _intake(message_id)
    if not row:
        return result_screen("Reply is gone", f"{_clean(message_id, 40)} is no longer waiting.")
    if str(row.get("state")) == "needs_owner" and not str(row.get("draft_text") or "").strip():
        body = (
            f"To: {_clean(row.get('sender') or row.get('chat_id'), 60)}\n"
            f"Intent: {_clean(row.get('intent'), 24)} · no rule fitted\n"
            f"They wrote: {_clean(row.get('text'), 600)}\n\n"
            "Nothing is drafted for this one. Press Write, then type the answer in this chat; "
            "you will read it once more before it can leave.\n"
            f"Last sync: {_now()}"
        )
        rows = (_row(_btn("✍️ Write the answer", f"mw:{message_id}"),
                     _btn("❌ Skip", f"mr:{message_id}")),
                _row(_btn("⬅ Needs owner", "own:0")))
        return Screen(title=f"✍️ No rule fitted · {_clean(row.get('sender') or row.get('chat_id'), 32)}",
                      body=body, kind=DETAIL, rows=rows)
    body = (
        f"To: {_clean(row.get('sender') or row.get('chat_id'), 60)}\n"
        f"Intent: {_clean(row.get('intent'), 24)} · confidence {_clean(row.get('confidence'), 8)}"
        f" · {_clean(row.get('matched_by'), 40)}\n"
        f"They wrote: {_clean(row.get('text'), 400)}\n\n"
        f"{_clean(row.get('draft_text'), 1200)}\n\n"
        "One press sends exactly this text, once. An edit is a new approval.\n"
        f"Last sync: {_now()}"
    )
    rows = (_row(_btn("✅ Send", f"md:{message_id}:{vacation_send.text_tag(row.get('draft_text'))}"), _btn("❌ Skip", f"mr:{message_id}")),
            _row(_btn("⬅ Approvals", "ta:0")))
    return Screen(title=f"↩ Reply · {_clean(row.get('sender') or row.get('chat_id'), 40)}",
                  body=body, kind=DETAIL, rows=rows)


# ── actions ─────────────────────────────────────────────────────────────────

def _verify(member_id: str) -> Screen:
    """Manual attestation: the owner says they saw it, and the record says exactly that."""
    try:
        row = directory.set_field(member_id, "optin_state", "verified",
                                  source="operator attestation",
                                  detail="marked from the /testing card",
                                  evidence={"verified": True, "source": "operator attestation"})
    except directory.TesterError as exc:
        return result_screen("Not marked verified", str(exc)[:300])
    return result_screen("Marked verified",
                         f"{row['id']} · opt-in verified by operator attestation, "
                         f"not by a Play or Apple read.")


def _suppress(tester_id: str) -> Screen:
    try:
        row = directory.suppress(tester_id, scope="all", reason="requested from /testing",
                                 source="telegram card")
    except directory.TesterError as exc:
        return result_screen("Could not suppress", str(exc)[:300])
    return result_screen("Opted out", f"{_name(row)} will not be contacted again, in any campaign.")


def _send(draft_id: str, shown: str) -> dict[str, Any]:
    """Approve and send one draft — the only outbound path this module exposes.

    ``shown`` is the tag of the words on the pressed card: approval binds to those,
    so a draft edited since is refused.
    """
    draft = outreach.find_draft(outreach.load_config(), draft_id)
    if draft and shown != vacation_send.text_tag(draft.get("body")):
        return {"ok": False, "error": "the draft changed since that card was drawn — "
                                      "open it again and read the new words"}
    outreach.approve(draft_id, note="approved from /testing", by="telegram card")
    return outreach.post_approved(draft_id)


def _reject(draft_id: str) -> Screen:
    try:
        outreach.reject(draft_id, note="rejected from /testing")
    except outreach.OutreachError as exc:
        return result_screen("Could not reject", str(exc)[:300])
    return result_screen("Rejected", f"Draft {_clean(draft_id, 24)} will not be sent.")


def _send_reply(message_id: str, shown: str) -> Screen:
    """The only path from a drafted answer to a person: the owner's press."""
    try:
        result = vacation_send.deliver(message_id, by="telegram card", expect_text_tag=shown)
    except vacation_send.DeliveryRefused as exc:
        return result_screen("Not sent", str(exc)[:400])
    return result_screen("Sent", f"{_clean(message_id, 24)} · message "
                                 f"{_clean(result.get('message_id'), 24)}")


def _skip_reply(message_id: str) -> Screen:
    try:
        vacation.hand_to_owner(message_id, reason="skipped from /testing")
    except Exception as exc:  # noqa: BLE001 — a skip must answer even when the row is gone
        return result_screen("Could not skip", f"{type(exc).__name__}: {_clean(str(exc), 200)}")
    return result_screen("Skipped", f"{_clean(message_id, 24)} stays unsent. You can answer it yourself.")


async def handle(action: Any) -> Screen | None:
    """Route one press. An unknown route falls back to the overview, never to silence."""
    route = str(getattr(action, "key", "") or "root")

    if route.startswith("send:"):
        draft_id, _, shown = route.split(":", 1)[1].partition(":")
        try:
            result = await asyncio.to_thread(_send, draft_id, shown)
        except Exception as exc:  # noqa: BLE001 — a transport error must still answer
            return result_screen("Not sent", f"{type(exc).__name__}: {_clean(str(exc), 200)}")
        if result.get("ok"):
            # post_approved reports the sent message on the post, not at the top level; an
            # empty id here reads like "it said Sent but nothing went out".
            post = result.get("post") or {}
            message_id = (result.get("message_id") or post.get("message_id")
                          or post.get("id") or "")
            return result_screen("Sent", f"Draft {_clean(draft_id, 24)} · "
                                          f"message {_clean(message_id, 24) or 'sent'}")
        return result_screen("Not sent", _clean(result.get("error") or "the gate refused it", 300))
    if route.startswith("rej:"):
        return _reject(route.split(":", 1)[1])
    if route.startswith("v:"):
        return _verify(route.split(":", 1)[1])
    if route.startswith("s:"):
        return _suppress(route.split(":", 1)[1])
    if route.startswith("md:"):
        message_id, _, shown = route.split(":", 1)[1].partition(":")
        return _send_reply(message_id, shown)
    if route.startswith("mr:"):
        return _skip_reply(route.split(":", 1)[1])
    if route.startswith("m:"):
        return reply_screen(route.split(":", 1)[1])
    if route.startswith("ap:"):
        return approval_screen(route.split(":", 1)[1])
    if route.startswith("ta:"):
        return approvals_screen(route.split(":", 1)[1])
    if route.startswith("t:"):
        return tester_screen(route.split(":", 1)[1])
    if route.startswith("tl:"):
        return testers_screen(route.split(":", 1)[1])
    if str(getattr(action, "action", "") or "") == "answer":
        typed = str(getattr(action, "text", "") or "").strip()
        message_id = route.split(":", 1)[1] if ":" in route else ""
        if not typed or not message_id:
            return result_screen("Not saved", "An empty answer changes nothing.")
        try:
            vacation.edit(message_id, typed)
        except Exception as exc:  # noqa: BLE001 — a typed answer must answer, not raise
            return result_screen("Not saved", f"{type(exc).__name__}: {_clean(str(exc), 200)}")
        return reply_screen(message_id)

    if route.startswith("mw:"):
        message_id = route.split(":", 1)[1]
        row = _intake(message_id)
        if not row:
            return result_screen("Reply is gone", f"{_clean(message_id, 40)} is no longer waiting.")
        try:
            from navig.telegram.cards import await_text_reply  # noqa: PLC0415

            await_text_reply(action, "answer")
        except Exception as exc:  # noqa: BLE001 — the prompt is a convenience, never a hard stop
            return result_screen("Type it in the chat", f"Could not hold the prompt: "
                                                        f"{_clean(str(exc), 160)}")
        return Screen(title="✍️ Type the answer",
                      body=(f"Write your answer to {_clean(row.get('sender') or row.get('chat_id'), 40)} "
                            f"as a normal message in this chat.\n\n"
                            "It becomes a draft you will read once more before it can leave."),
                      kind=DETAIL, rows=(_row(_btn("⬅ Back", f"m:{message_id}")),))

    if route.startswith("own:"):
        return needs_owner_screen(route.split(":", 1)[1])
    if route.startswith("app:"):
        return applicants_screen(route.split(":", 1)[1])
    if route.startswith("act:"):
        return activity_screen(route.split(":", 1)[1])
    if route.startswith("rep:"):
        return report_screen(route.split(":", 1)[1])
    if route.startswith("set:"):
        return settings_screen(route.split(":", 1)[1])
    if route.startswith("cfg:"):
        return _settings_action(route.split(":", 1)[1])
    if route.startswith("c:"):
        return campaign_screen(route.split(":", 1)[1])
    return overview_screen()


