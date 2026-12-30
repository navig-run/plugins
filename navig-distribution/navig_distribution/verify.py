"""Roster verification: what a platform said, when it said it, and who it proves.

The directory can record that someone *claims* to be opted in. This module is how
a claim becomes a verification, and it is deliberately narrow:

* a verification comes from a **roster reading** — the Google Group member list, the
  Play Console's closed-test overview, or TestFlight's tester list — stored whole,
  with the moment it was read;
* a reading only ever speaks for **its own platform**. A TestFlight roster can never
  verify an Android membership, and asking it to is an error, not a guess;
* an identity that no membership matches is **reported**, never invented. A name on
  a roster is not an application, and creating a tester from one would fabricate
  demand as well as consent;
* earlier readings are **never overwritten**. "Opted in continuously for 14 days" is
  only a fact if the history that shows it still exists.

The readers (browser automation on the operator's machine, an App Store Connect API
key) live outside this plugin; they produce a JSON roster and this module turns it
into evidence. That split is what lets the logic be tested without a network.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from .store import DistributionStore, get_store

#: Which platform each roster source can speak for. Fail closed on anything else.
PLATFORM_BY_SOURCE: dict[str, str] = {
    "play_group": "android",        # groups.google.com member list, e.g. gaze-testers@
    "play_console": "android",      # Play Console → closed testing → testers overview
    "play_console_summary": "android",  # the console's own "N opted in" figure
    "testflight": "ios",            # App Store Connect → TestFlight → testers
}

#: Sources that report a count instead of naming people. A console summary can prove
#: the floor is met; it can never prove *who* met it, and it cannot show a drop-out.
AGGREGATE_SOURCES = frozenset({"play_console_summary"})

#: What one roster line may say. Anything else is a parsing bug, not a status.
ROSTER_STATUSES = ("opted_in", "installed", "invited", "removed", "not_opted_in", "unknown")
#: Statuses that prove the person is in the test right now.
OPTED_IN = frozenset({"opted_in", "installed"})


class VerifyError(ValueError):
    """A roster reading that would have produced a false verification."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_moment(value: str | datetime | None) -> datetime:
    if value in (None, ""):
        return datetime.now(timezone.utc)
    text = value if isinstance(value, str) else value.isoformat()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise VerifyError(f"{value!r} is not an ISO-8601 timestamp") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _normalise_identity(value: str) -> str:
    return str(value or "").strip().lower()


# ── writing a reading ───────────────────────────────────────────────────────

def record_snapshot(
    platform: str,
    source: str,
    entries: Iterable[dict[str, Any]],
    *,
    taken_at: str | datetime | None = None,
    project_id: str = "",
    note: str = "",
    store: DistributionStore | None = None,
) -> dict[str, Any]:
    """Store one roster reading. Returns a summary, never a verification.

    Recording is separate from applying on purpose: a reading can be inspected
    before anything is marked verified, and a bad parse can be discarded without
    having touched a single membership.
    """
    store = store or get_store()
    source_key = str(source or "").strip().lower()
    platform_key = str(platform or "").strip().lower()
    if source_key not in PLATFORM_BY_SOURCE:
        raise VerifyError(f"unknown roster source {source!r}; expected one of "
                          f"{sorted(PLATFORM_BY_SOURCE)}")
    expected = PLATFORM_BY_SOURCE[source_key]
    if platform_key != expected:
        raise VerifyError(
            f"a {source_key} roster can only verify {expected} memberships, not {platform_key}"
        )

    moment = _parse_moment(taken_at)
    if moment > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise VerifyError(f"a roster cannot have been read in the future ({_iso(moment)})")

    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in entries:
        identity = _normalise_identity(entry.get("identity") or entry.get("email")
                                       or entry.get("id"))
        if not identity:
            raise VerifyError("every roster entry needs an identity (an email address)")
        if identity in seen:
            raise VerifyError(f"{identity} appears twice in one roster")
        seen.add(identity)
        status = str(entry.get("status") or "unknown").strip().lower()
        if status not in ROSTER_STATUSES:
            raise VerifyError(f"{identity}: unknown roster status {status!r}; "
                              f"expected one of {list(ROSTER_STATUSES)}")
        rows.append({"identity": identity, "status": status,
                     "display_name": str(entry.get("display_name") or "").strip(),
                     "detail": str(entry.get("detail") or "").strip()})

    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1

    snapshot_id = f"snap-{moment.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(2)}"
    store.upsert("verification_snapshots", {"id": snapshot_id}, {
        "id": snapshot_id,
        "platform": platform_key,
        "source": source_key,
        "project_id": str(project_id or ""),
        "taken_at": _iso(moment),
        "entry_count": len(rows),
        "counts": json.dumps(counts, sort_keys=True),
        "note": str(note or ""),
        "recorded_at": _now(),
    })
    for row in rows:
        store._write(
            "INSERT INTO verification_entries (snapshot_id, identity, status, display_name, detail) "
            "VALUES (?, ?, ?, ?, ?)",
            (snapshot_id, row["identity"], row["status"], row["display_name"], row["detail"]),
        )
    return {"id": snapshot_id, "platform": platform_key, "source": source_key,
            "taken_at": _iso(moment), "entries": len(rows), "counts": counts}


def record_reading(
    platform: str,
    source: str,
    *,
    people: int,
    taken_at: str | datetime | None = None,
    project_id: str = "",
    note: str = "",
    store: DistributionStore | None = None,
) -> dict[str, Any]:
    """Record a console's own count, e.g. "12 testers opted in".

    Some platforms publish a number and no list. That number is real evidence for
    the floor and useless for identity, so it is stored as an aggregate reading:
    it can satisfy "at least 12 opted in", and it can never verify a person.
    """
    store = store or get_store()
    source_key = str(source or "").strip().lower()
    platform_key = str(platform or "").strip().lower()
    if source_key not in AGGREGATE_SOURCES:
        raise VerifyError(
            f"{source!r} is not an aggregate source; a roster reading names people, "
            f"an aggregate reading is one of {sorted(AGGREGATE_SOURCES)}")
    expected = PLATFORM_BY_SOURCE[source_key]
    if platform_key != expected:
        raise VerifyError(
            f"a {source_key} reading can only speak for {expected}, not {platform_key}")
    count = int(people)
    if count < 0:
        raise VerifyError("a count of opted-in people cannot be negative")
    moment = _parse_moment(taken_at)
    if moment > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise VerifyError(f"a reading cannot come from the future ({_iso(moment)})")
    snapshot_id = f"snap-{moment.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(2)}"
    counts = {"opted_in": count}
    store.upsert("verification_snapshots", {"id": snapshot_id}, {
        "id": snapshot_id,
        "platform": platform_key,
        "source": source_key,
        "project_id": str(project_id or ""),
        "taken_at": _iso(moment),
        "entry_count": 0,
        "counts": json.dumps(counts, sort_keys=True),
        "note": ("aggregate: " + note).strip(),
        "recorded_at": _now(),
    })
    return {"id": snapshot_id, "platform": platform_key, "source": source_key,
            "taken_at": _iso(moment), "people": count, "aggregate": True, "counts": counts,
            "drop": _drop_since_previous(store, platform_key, project_id, count, snapshot_id)}


def _drop_since_previous(store: DistributionStore, platform: str, project_id: str,
                         count: int, snapshot_id: str) -> dict[str, Any] | None:
    """If this reading is lower than the one before it, say so — that is the clock resetting."""
    rows = store._read_all(
        "SELECT id, counts FROM verification_snapshots WHERE platform = ? AND project_id = ? "
        "AND id != ? ORDER BY taken_at DESC LIMIT 1", (platform, str(project_id or ""), snapshot_id))
    if not rows:
        return None
    try:
        previous = json.loads(rows[0]["counts"] or "{}").get("opted_in")
    except (TypeError, ValueError):
        return None
    if previous is None:
        return None
    before = int(previous)
    if count < before:
        return {"from": before, "to": count, "lost": before - count}
    return None


# ── reading a snapshot back ─────────────────────────────────────────────────

def snapshot(snapshot_id: str, *, store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    row = store._read_one("SELECT * FROM verification_snapshots WHERE id = ?", (snapshot_id,))
    if not row:
        raise VerifyError(f"no snapshot {snapshot_id!r}")
    out = dict(row)
    try:
        out["counts"] = json.loads(out.get("counts") or "{}")
    except ValueError:
        out["counts"] = {}
    out["entries"] = [dict(entry) for entry in store._read_all(
        "SELECT identity, status, display_name, detail FROM verification_entries "
        "WHERE snapshot_id = ? ORDER BY identity", (snapshot_id,))]
    return out


def snapshots(*, platform: str | None = None, project_id: str | None = None,
              store: DistributionStore | None = None) -> list[dict[str, Any]]:
    """Readings oldest first — the order a streak has to be computed in."""
    store = store or get_store()
    clauses, params = [], []
    if platform:
        clauses.append("platform = ?")
        params.append(platform)
    if project_id:
        clauses.append("project_id = ?")
        params.append(project_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = store._read_all(
        f"SELECT * FROM verification_snapshots{where} ORDER BY taken_at, recorded_at", tuple(params))
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["counts"] = json.loads(item.get("counts") or "{}")
        except ValueError:
            item["counts"] = {}
        out.append(item)
    return out


# ── applying a reading ──────────────────────────────────────────────────────

def apply_snapshot(snapshot_id: str, *, project_id: str = "",
                   store: DistributionStore | None = None) -> dict[str, Any]:
    """Mark what this reading proves, and report everything it does not.

    Only opted-in/installed lines verify an opt-in. An ``invited`` line moves an
    invitation to ``sent`` — that is what the roster shows — but never to accepted.
    """
    store = store or get_store()
    snap = snapshot(snapshot_id, store=store)
    if not snap["entries"]:
        raise VerifyError("an aggregate reading names nobody; there is nothing to apply")
    campaign = str(project_id or snap.get("project_id") or "")

    verified: list[dict[str, str]] = []
    invited: list[dict[str, str]] = []
    unmatched: list[str] = []
    skipped: list[dict[str, str]] = []

    for entry in snap["entries"]:
        tester = None
        try:
            from . import testers as directory  # noqa: PLC0415 — avoids an import cycle
            tester = directory.find_tester(entry["identity"], store=store)
            if tester is None:
                unmatched.append(entry["identity"])
                continue
            member = _membership_for(store, tester["id"], campaign, snap["platform"])
            if member is None:
                skipped.append({"identity": entry["identity"], "why": "no membership for this campaign"})
                continue
            if entry["status"] in OPTED_IN:
                directory.set_field(
                    member["id"], "optin_state", "verified",
                    source=f"{snap['source']} roster read {snap['taken_at']}",
                    detail=entry.get("detail") or f"listed as {entry['status']}",
                    evidence={"verified": True, "snapshot_id": snap["id"], "taken_at": snap["taken_at"],
                              "source": snap["source"], "platform": snap["platform"],
                              "status": entry["status"]},
                    store=store,
                )
                verified.append({"identity": entry["identity"], "membership": member["id"]})
            elif entry["status"] == "invited":
                if member.get("invitation_state") in ("none", "prepared", "approved"):
                    directory.set_field(
                        member["id"], "invitation_state", "sent",
                        source=f"{snap['source']} roster read {snap['taken_at']}",
                        detail="invitation delivered, per the platform roster",
                        evidence={"snapshot_id": snap["id"], "taken_at": snap["taken_at"]},
                        store=store,
                    )
                invited.append({"identity": entry["identity"], "membership": member["id"]})
            elif entry["status"] in ("removed", "not_opted_in"):
                skipped.append({"identity": entry["identity"],
                                "why": f"roster says {entry['status']} — not a verification"})
        except Exception as exc:  # noqa: BLE001 — one bad row must not lose the report
            skipped.append({"identity": entry["identity"], "why": f"{type(exc).__name__}: {exc}"})

    return {"snapshot_id": snap["id"], "platform": snap["platform"], "source": snap["source"],
            "taken_at": snap["taken_at"], "verified": verified, "invitations": invited,
            "unmatched": unmatched, "skipped": skipped}


def _membership_for(store: DistributionStore, tester_id: str, project_id: str,
                    platform: str) -> dict[str, Any] | None:
    if not project_id:
        return None
    row = store._read_one(
        "SELECT * FROM tester_memberships WHERE tester_id = ? AND project_id = ? AND platform = ?",
        (tester_id, project_id, platform))
    return store.decode("tester_memberships", row) if row else None


# ── continuity: the 12-testers-14-days question ─────────────────────────────

def continuity(platform: str = "android", *, project_id: str = "gaze",
               required: int = 12, as_of: str | datetime | None = None,
               store: DistributionStore | None = None) -> dict[str, Any]:
    """How long the opted-in floor has held, using only what was actually read.

    A streak survives a gap between readings when the same people appear in the
    next reading; it breaks when someone who was opted in is missing or no longer
    opted in. Missing data is reported as *unknown*, never counted as continuity.

    An aggregate reading ("12 opted in") can carry the floor, but it names nobody:
    switching between aggregate and per-person readings restarts the streak, because
    the two kinds cannot prove the same people stayed in.
    """
    store = store or get_store()
    moment = _parse_moment(as_of)
    readings = []
    for snap in snapshots(platform=platform, project_id=project_id or None, store=store):
        if _parse_moment(snap["taken_at"]) > moment:
            continue
        detail = snapshot(snap["id"], store=store)
        aggregate = not detail["entries"]
        opted = {entry["identity"] for entry in detail["entries"] if entry["status"] in OPTED_IN}
        people = int((detail.get("counts") or {}).get("opted_in") or 0) if aggregate else len(opted)
        readings.append({"id": snap["id"], "taken_at": snap["taken_at"], "opted_in": opted,
                         "kind": "aggregate" if aggregate else "roster",
                         "people": people, "source": detail.get("source", "")})

    if not readings:
        return {"readings": 0, "people": 0, "continuous_since": None, "days": 0.0,
                "required": required, "floor_met": False, "breaks": [],
                "note": "no roster has been read yet — nothing is verified"}

    start = readings[0]["taken_at"]
    breaks: list[dict[str, Any]] = []
    kind_changes = 0
    for previous, current in zip(readings, readings[1:]):
        if previous["kind"] != current["kind"]:
            # Aggregate and per-person readings cannot prove the same thing about the
            # same people, so the streak restarts here rather than being assumed.
            kind_changes += 1
            breaks.append({"after": previous["taken_at"], "at": current["taken_at"],
                           "lost": [], "reason": f"reading kind changed to {current['kind']}"})
            start = current["taken_at"]
            continue
        lost = previous["opted_in"] - current["opted_in"]
        # A count names nobody, so crossing the floor is the only drop it can show;
        # the time before the floor was (re)reached never counts towards it.
        crossed = (previous["people"] >= required) != (current["people"] >= required)
        if lost or crossed:
            brk: dict[str, Any] = {"after": previous["taken_at"], "at": current["taken_at"],
                                   "lost": sorted(lost)}
            if not lost:
                brk["reason"] = (f"reached the floor of {required}"
                                 if current["people"] >= required
                                 else f"fell below the floor of {required}")
            breaks.append(brk)
            start = current["taken_at"]

    latest = readings[-1]
    people = latest["people"]
    since = _parse_moment(start)
    days = max(0.0, (moment - since).total_seconds() / 86400)
    if breaks:
        note = "counted from the last reading where nobody dropped out"
        if kind_changes:
            note = "counted from the last change of reading kind or drop-out"
    else:
        note = "no drop-outs between readings"
    return {
        "readings": len(readings),
        "people": people,
        "continuous_since": start,
        "days": round(days, 2),
        "required": required,
        "floor_met": people >= required,
        "breaks": breaks,
        "kind": latest["kind"],
        "source": latest["source"],
        "note": note,
    }
