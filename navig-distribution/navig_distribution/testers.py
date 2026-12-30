"""The tester directory: one person, one identity, many campaign memberships.

A tester is a person, not a chat and not a Play Console number. The same human
may test GAZE on Android and SCHEMA on iOS, and that must stay **one** identity
with two memberships — otherwise every count downstream is a guess.

Two rules the rest of the system relies on:

* **Provenance or it did not happen.** Every state change appends a
  ``tester_events`` row (from → to, source, timestamp). A count without a trail
  is exactly the kind of number this directory exists to stop.
* **Verified is not the same as self-reported.** Marking an install verified
  needs evidence that carries ``verified: True``; a tester's own "I installed it"
  is stored as ``self_reported`` and never becomes ``verified`` by time passing.

Onboarding states run ``applicant → validated → invitation_prepared →
invitation_approved → invited → accepted → installed → active/feedback →
completed``, with ``blocked``, ``declined``, ``opted_out`` and ``unverified`` as
side states. ``invited``, ``accepted`` and ``installed`` are deliberately three
different things.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any, Iterable

from .store import DistributionStore, get_store

# ── vocabulary ──────────────────────────────────────────────────────────────

ONBOARDING_STATES = (
    "applicant", "validated", "invitation_prepared", "invitation_approved",
    "invited", "accepted", "installed", "active", "completed",
)
SIDE_STATES = ("blocked", "declined", "opted_out", "unverified")
ALL_STATES = ONBOARDING_STATES + SIDE_STATES
_RANK = {state: index for index, state in enumerate(ONBOARDING_STATES)}

PLATFORMS = ("android", "ios")
INVITATION_STATES = ("none", "prepared", "approved", "sent", "accepted", "declined")
OPTIN_STATES = ("unknown", "self_reported", "verified", "not_opted_in", "opted_out")
INSTALL_STATES = ("unknown", "self_reported", "verified", "not_installed", "uninstalled")
PARTICIPATION = ("active", "paused", "completed", "withdrawn", "opted_out")
SUPPRESS_SCOPES = ("all", "campaign", "product", "channel")

#: Fields an operator may set on a membership, and the values each accepts.
STATES_BY_FIELD = {
    "state": ALL_STATES,
    "invitation_state": INVITATION_STATES,
    "optin_state": OPTIN_STATES,
    "install_state": INSTALL_STATES,
    "participation": PARTICIPATION,
}
MEMBER_FIELDS = tuple(STATES_BY_FIELD) + ("product", "track", "blocking_issue",
                                          "feedback_status", "next_action")
#: The only fields where a value claims outside verification, and so needs evidence.
_VERIFIED_VALUES = {"optin_state": "verified", "install_state": "verified"}


class TesterError(ValueError):
    """A directory write that would have produced a lie."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4)}"


# ── identities ──────────────────────────────────────────────────────────────

def _normalise_handle(value: str | None) -> str:
    text = str(value or "").strip()
    return text[1:] if text.startswith("@") else text


def _normalise_email(value: str | None) -> str:
    """The key a platform roster matches on: lower-case, trimmed, no display name."""
    text = str(value or "").strip().lower()
    if "<" in text and ">" in text:
        # "Çağatay <cgty@example.com>" is one of Google Groups' two shapes.
        text = text[text.find("<") + 1: text.find(">")].strip()
    return text


def find_tester(identifier: str, *, store: DistributionStore | None = None) -> dict[str, Any] | None:
    """Resolve a tester by internal id, Telegram id, @username, or email."""
    store = store or get_store()
    needle = str(identifier or "").strip()
    if not needle:
        return None
    for column in ("id", "telegram_id"):
        row = store._read_one(f"SELECT * FROM testers WHERE {column} = ?", (needle,))
        if row:
            return store.decode("testers", row)
    email = _normalise_email(needle)
    if "@" in email:
        row = store._read_one("SELECT * FROM testers WHERE email = ?", (email,))
        if row:
            return store.decode("testers", row)
    handle = _normalise_handle(needle)
    row = store._read_one("SELECT * FROM testers WHERE lower(username) = lower(?)", (handle,))
    return store.decode("testers", row) if row else None


def upsert_tester(
    *,
    telegram_id: str | int | None = None,
    username: str | None = None,
    email: str | None = None,
    display_name: str | None = None,
    language: str | None = None,
    source: str = "",
    last_interaction: str | None = None,
    store: DistributionStore | None = None,
) -> dict[str, Any]:
    """One identity per person: match on Telegram id, then email, then username.

    A person who appears on Telegram as ``@x`` and later writes from another
    account is *not* merged automatically — merging two people is not something a
    guess may do. Link them explicitly with :func:`link_telegram` or
    :func:`link_email`. The email matters more than it looks: it is the only key a
    Play group roster or a TestFlight list can match on.
    """
    store = store or get_store()
    handle = _normalise_handle(username)
    address = _normalise_email(email)
    existing = None
    if telegram_id not in (None, ""):
        existing = find_tester(str(telegram_id), store=store)
    if existing is None and address:
        existing = find_tester(address, store=store)
    if existing is None and handle:
        existing = find_tester(handle, store=store)
    now = _now()
    if existing is None:
        row = {
            "id": _new_id("tst"),
            "telegram_id": str(telegram_id) if telegram_id not in (None, "") else None,
            "username": handle or None,
            "email": address or None,
            "display_name": str(display_name or handle or address or "Unknown"),
            "language": str(language or ""),
            "source": str(source or ""),
            "evidence": [],
            "suppressed": 0,
            "suppress_scope": "",
            "suppress_reason": "",
            "last_interaction": last_interaction or now,
            "notes": "",
            "created_at": now,
            "updated_at": now,
        }
        store.upsert("testers", {"id": row["id"]}, row)
        _event(store, row["id"], None, "identity_created",
               to_value=str(row["telegram_id"] or address or handle or ""), source=source or "directory")
        return find_tester(row["id"], store=store) or row

    patch: dict[str, Any] = {"updated_at": now}
    if telegram_id not in (None, "") and not existing.get("telegram_id"):
        patch["telegram_id"] = str(telegram_id)
    if handle and not existing.get("username"):
        patch["username"] = handle
    if address and not existing.get("email"):
        owner = store._read_one("SELECT id FROM testers WHERE email = ?", (address,))
        if owner and owner["id"] != existing["id"]:
            raise TesterError(
                f"email {address} already belongs to {owner['id']}; merge explicitly with "
                f"`navig distribution testers link-email`"
            )
        patch["email"] = address
    if display_name and display_name != existing.get("display_name"):
        patch["display_name"] = str(display_name)
    if language and language != existing.get("language"):
        patch["language"] = str(language)
    if last_interaction:
        patch["last_interaction"] = last_interaction
    store.upsert("testers", {"id": existing["id"]}, {**existing, **patch})
    return find_tester(existing["id"], store=store) or existing


def link_email(tester_id: str, email: str, *, source: str = "manual",
               store: DistributionStore | None = None) -> dict[str, Any]:
    """Attach an email to an existing identity — an explicit merge, never a guess."""
    store = store or get_store()
    tester = find_tester(tester_id, store=store)
    if not tester:
        raise TesterError(f"no tester {tester_id!r}")
    address = _normalise_email(email)
    if not address or "@" not in address:
        raise TesterError(f"{email!r} is not an email address")
    owner = store._read_one("SELECT id FROM testers WHERE email = ?", (address,))
    if owner and owner["id"] != tester["id"]:
        raise TesterError(f"email {address} already belongs to {owner['id']}")
    store.upsert("testers", {"id": tester["id"]},
                 {**tester, "email": address, "updated_at": _now()})
    _event(store, tester["id"], None, "email_linked", to_value=address, source=source)
    return find_tester(tester["id"], store=store) or tester


def link_telegram(tester_id: str, telegram_id: str | int, *, source: str = "manual",
                  store: DistributionStore | None = None) -> dict[str, Any]:
    """Attach a Telegram id to an existing identity (an explicit operator merge)."""
    store = store or get_store()
    tester = find_tester(tester_id, store=store)
    if not tester:
        raise TesterError(f"no tester {tester_id!r}")
    other = find_tester(str(telegram_id), store=store)
    if other and other["id"] != tester["id"]:
        raise TesterError(f"telegram id {telegram_id} already belongs to {other['id']}")
    store.upsert("testers", {"id": tester["id"]},
                 {**tester, "telegram_id": str(telegram_id), "updated_at": _now()})
    _event(store, tester["id"], None, "telegram_linked", to_value=str(telegram_id), source=source)
    return find_tester(tester["id"], store=store) or tester


# ── memberships ─────────────────────────────────────────────────────────────

def add_membership(tester_id: str, project_id: str, *, platform: str = "android",
                   product: str = "", track: str = "", state: str = "applicant",
                   source: str = "", store: DistributionStore | None = None,
                   ) -> dict[str, Any]:
    """A campaign membership: one person × one project × one platform."""
    store = store or get_store()
    if platform not in PLATFORMS:
        raise TesterError(f"platform must be one of {', '.join(PLATFORMS)}")
    if state not in ALL_STATES:
        raise TesterError(f"unknown onboarding state: {state!r}")
    tester = find_tester(tester_id, store=store)
    if not tester:
        raise TesterError(f"no tester {tester_id!r} — create the identity first")
    row = store._read_one(
        "SELECT * FROM tester_memberships WHERE tester_id = ? AND project_id = ? AND platform = ?",
        (tester["id"], project_id, platform))
    if row:
        return store.decode("tester_memberships", row)
    now = _now()
    member = {
        "id": _new_id("mem"), "tester_id": tester["id"], "project_id": project_id,
        "platform": platform, "product": product, "track": track, "state": state,
        "invitation_state": "none", "optin_state": "unknown", "install_state": "unknown",
        "participation": "active", "verified_at": None, "verified_by": "",
        "blocking_issue": "", "feedback_status": "none", "next_action": "",
        "updated_at": now,
    }
    store.upsert("tester_memberships", {"id": member["id"]}, member)
    _event(store, tester["id"], member["id"], "membership_created", to_value=state,
           source=source or "directory", detail=f"{project_id}/{platform}")
    return member


def _require_membership(member_id: str, store: DistributionStore) -> dict[str, Any]:
    row = store._read_one("SELECT * FROM tester_memberships WHERE id = ?", (member_id,))
    if not row:
        raise TesterError(f"no membership {member_id!r}")
    return store.decode("tester_memberships", row)


def set_state(member_id: str, state: str, *, source: str, detail: str = "",
              evidence: dict[str, Any] | None = None,
              store: DistributionStore | None = None) -> dict[str, Any]:
    """Move a membership to a new onboarding state, with provenance.

    Backwards moves are allowed (a claim can be withdrawn) but always recorded;
    skipping is recorded too — the directory reports the truth, not a tidy story.
    """
    store = store or get_store()
    if state not in ALL_STATES:
        raise TesterError(f"unknown onboarding state: {state!r} (expected one of {', '.join(ALL_STATES)})")
    member = _require_membership(member_id, store)
    if member["state"] == state:
        return member
    if state in ("accepted", "installed") and (evidence or {}).get("verified") is not True:
        raise TesterError(
            f"{state} needs verified evidence — record the tester's own words as "
            f"self-reported instead (set_state source='self_report')")
    now = _now()
    patch = {"state": state, "updated_at": now}
    if (evidence or {}).get("verified") is True:
        patch["verified_at"] = now
        patch["verified_by"] = str((evidence or {}).get("source") or source)
    if evidence:
        evidence_row = {"kind": "state", "value": state, "source": source,
                        "detail": detail, "at": now, **evidence}
        tester = find_tester(member["tester_id"], store=store) or {}
        rows = list(tester.get("evidence") or [])
        rows.append(evidence_row)
        store.upsert("testers", {"id": member["tester_id"]},
                     {**tester, "evidence": rows, "updated_at": now})
    store.upsert("tester_memberships", {"id": member["id"]}, {**member, **patch})
    _event(store, member["tester_id"], member["id"], "state_changed",
           from_value=member["state"], to_value=state, source=source, detail=detail)
    return _require_membership(member["id"], store)


def set_field(member_id: str, field: str, value: str, *, source: str, detail: str = "",
              evidence: dict[str, Any] | None = None,
              store: DistributionStore | None = None) -> dict[str, Any]:
    """Set one membership field; a 'verified' value needs verified evidence."""
    store = store or get_store()
    if field not in MEMBER_FIELDS:
        raise TesterError(f"field cannot be set: {field!r} (one of {', '.join(MEMBER_FIELDS)})")
    value = "" if value is None else str(value)
    allowed = STATES_BY_FIELD.get(field)
    if allowed and value not in allowed:
        raise TesterError(f"{field} must be one of {', '.join(allowed)}")
    if _VERIFIED_VALUES.get(field) == value and (evidence or {}).get("verified") is not True:
        raise TesterError(
            f"{field} cannot be 'verified' without verified evidence — use "
            f"'self_reported' for the tester's own statement")
    member = _require_membership(member_id, store)
    now = _now()
    patch: dict[str, Any] = {field: value, "updated_at": now}
    if _VERIFIED_VALUES.get(field) == value:
        patch["verified_at"] = now
        patch["verified_by"] = str((evidence or {}).get("source") or source)
    store.upsert("tester_memberships", {"id": member["id"]}, {**member, **patch})
    _event(store, member["tester_id"], member["id"], f"{field}_changed",
           from_value=str(member.get(field) or ""), to_value=value, source=source, detail=detail,
           evidence=evidence)
    return _require_membership(member["id"], store)


# ── suppression (opt-out) ───────────────────────────────────────────────────

def suppress(tester_id: str, *, scope: str = "all", reason: str = "", source: str = "operator",
             store: DistributionStore | None = None) -> dict[str, Any]:
    """Stop contacting someone. No approval is needed to *stop*.

    Scope narrows the promise: ``all`` (never again), ``campaign``, ``product``,
    ``channel``. It is retained even when memberships are archived.
    """
    store = store or get_store()
    if scope not in SUPPRESS_SCOPES:
        raise TesterError(f"scope must be one of {', '.join(SUPPRESS_SCOPES)}")
    tester = find_tester(tester_id, store=store)
    if not tester:
        raise TesterError(f"no tester {tester_id!r}")
    now = _now()
    store.upsert("testers", {"id": tester["id"]},
                 {**tester, "suppressed": 1, "suppress_scope": scope,
                  "suppress_reason": reason, "suppressed_at": now, "updated_at": now})
    _event(store, tester["id"], None, "suppressed", to_value=scope, source=source, detail=reason)
    return find_tester(tester["id"], store=store) or tester


def unsuppress(tester_id: str, *, reason: str = "", source: str = "operator",
               store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    tester = find_tester(tester_id, store=store)
    if not tester:
        raise TesterError(f"no tester {tester_id!r}")
    now = _now()
    store.upsert("testers", {"id": tester["id"]},
                 {**tester, "suppressed": 0, "suppress_scope": "", "suppress_reason": "",
                  "suppressed_at": None, "updated_at": now})
    _event(store, tester["id"], None, "unsuppressed", source=source, detail=reason)
    return find_tester(tester["id"], store=store) or tester


def is_suppressed(tester: dict[str, Any] | None, *, project_id: str = "",
                  product: str = "") -> bool:
    """True when outreach to this person must not happen (fail closed on 'all')."""
    if not tester:
        return True
    if not tester.get("suppressed"):
        return False
    scope = str(tester.get("suppress_scope") or "all")
    if scope == "all":
        return True
    # A narrowed opt-out applies unless both sides name a context and they differ:
    # nothing records which campaign or product was meant yet, so it fails closed.
    if scope in ("campaign", "product"):
        meant = str(tester.get(f"suppress_{scope}") or "")
        asked = project_id if scope == "campaign" else product
        return not meant or not asked or asked == meant
    return True  # channel: narrower than the recipient, treat as suppressed for sends


# ── reads ───────────────────────────────────────────────────────────────────

def _memberships(store: DistributionStore, tester_id: str) -> list[dict[str, Any]]:
    rows = store._read_all(
        "SELECT * FROM tester_memberships WHERE tester_id = ? "
        "ORDER BY project_id, platform", (tester_id,))
    return [store.decode("tester_memberships", row) for row in rows]


def tester_detail(tester_id: str, *, store: DistributionStore | None = None) -> dict[str, Any]:
    store = store or get_store()
    tester = find_tester(tester_id, store=store)
    if not tester:
        raise TesterError(f"no tester {tester_id!r}")
    events = store._read_all(
        "SELECT * FROM tester_events WHERE tester_id = ? ORDER BY at DESC, id DESC LIMIT 50",
        (tester["id"],))
    return {**tester, "memberships": _memberships(store, tester["id"]),
            "events": [store.decode("tester_events", row) for row in events]}


def list_testers(*, project_id: str | None = None, platform: str | None = None,
                 state: str | None = None, suppressed: bool | None = None,
                 query: str | None = None, limit: int = 200,
                 store: DistributionStore | None = None) -> list[dict[str, Any]]:
    """Filter the directory. Every filter applies to memberships, never to guesses."""
    store = store or get_store()
    sql = "SELECT DISTINCT t.* FROM testers t"
    clause: list[str] = []
    params: list[Any] = []
    if project_id or platform or state:
        sql += " JOIN tester_memberships m ON m.tester_id = t.id"
        if project_id:
            clause.append("m.project_id = ?")
            params.append(project_id)
        if platform:
            clause.append("m.platform = ?")
            params.append(platform)
        if state:
            clause.append("m.state = ?")
            params.append(state)
    if suppressed is not None:
        clause.append("t.suppressed = ?")
        params.append(1 if suppressed else 0)
    if query:
        clause.append("(lower(t.display_name) LIKE lower(?) OR lower(coalesce(t.username,'')) LIKE lower(?)"
                      " OR coalesce(t.telegram_id,'') = ?)")
        params.extend([f"%{query}%", f"%{query}%", str(query)])
    if clause:
        sql += " WHERE " + " AND ".join(clause)
    sql += " ORDER BY coalesce(t.last_interaction, t.updated_at) DESC LIMIT ?"
    params.append(int(limit))
    rows = [store.decode("testers", row) for row in store._read_all(sql, tuple(params))]
    for row in rows:
        row["memberships"] = _memberships(store, row["id"])
    return rows


def directory_counts(*, store: DistributionStore | None = None) -> dict[str, Any]:
    """Headline counts for the overview card, each derived from rows (not estimates)."""
    store = store or get_store()
    testers = list_testers(limit=10_000, store=store)
    by_state: dict[str, int] = {}
    by_project: dict[str, dict[str, int]] = {}
    for tester in testers:
        for member in tester["memberships"]:
            by_state[member["state"]] = by_state.get(member["state"], 0) + 1
            bucket = by_project.setdefault(member["project_id"], {})
            bucket[member["platform"]] = bucket.get(member["platform"], 0) + 1
    return {"testers": len(testers),
            "suppressed": sum(1 for t in testers if t.get("suppressed")),
            "by_state": by_state, "by_project": by_project}


# ── legacy import ───────────────────────────────────────────────────────────

def import_legacy_leads(rows: Iterable[dict[str, Any]] | dict[str, Any], *,
                        source: str = "legacy ~/campaign",
                        store: DistributionStore | None = None,
                        project_id: str = "gaze") -> dict[str, int]:
    """Bring the outpost runner's adopted leads in as identities (idempotent).

    ``rows`` is that runner's lead list: ``{chat_id, adopted_at, source, title,
    username}``. The runner's own file is ``{"adopted": {chat_id: row}}``, so the
    dict shape is accepted rather than making every caller unwrap it first.
    A lead adopted by a human is recorded as ``self_reported``: the adoption is
    its evidence, and it is not a platform verification.
    """
    store = store or get_store()
    if isinstance(rows, dict):
        if isinstance(rows.get("leads"), list):
            rows = rows["leads"]
        else:
            pairs = (rows.get("adopted") or {})
            rows = list(pairs.values()) if isinstance(pairs, dict) else list(pairs or [])
    created = updated = 0
    for row in rows:
        chat = str(row.get("chat_id") or row.get("chat") or "").strip()
        if not chat:
            continue
        name = str(row.get("title") or row.get("name") or "").strip()
        handle = str(row.get("username") or "").strip().lstrip("@") or None
        before = find_tester(chat, store=store)
        tester = upsert_tester(telegram_id=chat, username=handle, display_name=name or None,
                               source=source, store=store)
        member = add_membership(tester["id"], project_id, platform="android",
                                state="validated", source=source, store=store)
        if member["state"] == "validated" and member["optin_state"] != "verified":
            set_field(member["id"], "optin_state", "self_reported",
                      source=source, detail=f"adopted in {row.get('source') or source}",
                      store=store)
        if before:
            updated += 1
        else:
            created += 1
    return {"created": created, "updated": updated}


def import_journal(rows: Iterable[dict[str, Any]], *, source: str = "legacy ~/campaign",
                   store: DistributionStore | None = None) -> dict[str, int]:
    """Bring the runner's send journal in as history, not as consent.

    The journal records that a message *was sent* (account, chat, message id, when) —
    never what it said. So each line becomes a ``legacy_send`` event and can move
    ``last_interaction`` forward; it can never mark a person opted in, and a line for
    an unknown chat is reported rather than turned into an identity.
    """
    store = store or get_store()
    events = skipped = unmatched = 0
    for row in rows:
        chat = str(row.get("chat_id") or row.get("chat") or "").strip()
        if not chat:
            skipped += 1
            continue
        found = find_tester(chat, store=store)
        if found is None:
            unmatched += 1
            continue
        message_id = str(row.get("message_id") or "")
        detail = f"{str(row.get('account') or '')} message {message_id}".strip()
        existing = store._read_one(
            "SELECT id FROM tester_events WHERE tester_id = ? AND kind = 'legacy_send' "
            "AND detail = ?", (found["id"], detail))
        if existing:
            skipped += 1
            continue
        _event(store, found["id"], None, "legacy_send", source=source, detail=detail,
               evidence={"account": str(row.get("account") or ""),
                         "message_id": message_id, "at": str(row.get("at") or "")})
        when = str(row.get("at") or "").strip()
        if when:
            store._write(
                "UPDATE testers SET last_interaction = ?, updated_at = ? WHERE id = ? "
                "AND (last_interaction IS NULL OR last_interaction < ?)",
                (when, _now(), found["id"], when))
        events += 1
    return {"events": events, "skipped": skipped, "unmatched": unmatched}


# ── internals ───────────────────────────────────────────────────────────────

def _event(store: DistributionStore, tester_id: str, membership_id: str | None, kind: str, *,
           from_value: str = "", to_value: str = "", source: str = "",
           detail: str = "", evidence: dict[str, Any] | None = None) -> None:
    """One line of the trail. Evidence is kept with the entry, so a later reader can
    re-check the claim instead of trusting the word ``verified``."""
    store._write(
        "INSERT INTO tester_events (tester_id, membership_id, kind, from_value, to_value,"
        " source, detail, evidence, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (tester_id, membership_id, kind, from_value, to_value, source, detail,
         store.encode("tester_events", {"evidence": evidence}).get("evidence"),
         _now()))
