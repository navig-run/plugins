"""Review cards across a brain link — one bot, the work stays where the post lives.

The problem it solves: on a linked install the operator's Telegram bot delivers every
button press to the **brain** (its webhook points there), while the card, the frozen
post and the commands that publish it live on the **producer** machine (the one that
ran ``navig social card``). The brain never saw the card, so a press answered
"This card no longer exists".

The fix is pull, not push — the brain never has to reach into a home PC:

1. **register** — after the producer sends a card it mirrors the full card row to the
   brain, tagged with ``origin`` = the linked device that owns it.
2. **decide** — the brain's press handler, seeing ``origin``, claims the mirror and
   records the decision (publish · skip · edit-with-text · regenerate) instead of
   running anything. Menu, details and queue views render from the mirror as usual.
3. **decisions** — the producer's card runner asks the brain every few seconds for
   decided cards it owns, runs the action locally (the same ``publish`` / ``skip`` /
   ``edit_caption`` / ``regenerate`` a local daemon would) and edits the card through
   the Bot API itself.
4. **settle** — the producer reports the outcome; the brain finishes or reopens its
   mirror so a second press is answered correctly.

Nothing takes the bot's webhook: chats keep reaching the brain. Without a brain link
nothing here runs and cards behave exactly as before.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from navig_social.social import approval_card as ac

log = logging.getLogger("navig_social.card_relay")

#: Deck path prefix for the relay routes (served by the brain's gateway).
ROUTE_PREFIX = "/api/deck/social/cards/relay"
#: The decisions a press can leave for the producer.
DECISIONS = frozenset({"publish", "skip", "edit", "regenerate"})
#: Card columns copied to the brain. ``state`` is deliberately absent: the brain
#: mirror starts ``open`` on (re-)register and only its own presses move it.
_MIRRORED = (
    "title", "content_hash", "post_id", "approve_argv", "skip_argv", "cwd", "chat_id",
    "message_id", "has_photo", "created_at", "expires_at", "preview_html", "media_kind",
    "media_name", "media_bytes", "destination", "destination_url", "content_id",
    "queue_json", "queue_pos", "scheduled_at", "edit_argv", "regen_argv", "networks_json",
)
_TIMEOUT_S = 10.0
#: Card states a producer may report back.
SETTLE_STATES = frozenset(
    {"open", "approved", "skipped", "failed", "superseded", "expired", "unknown"}
)


# ── brain side: the mirror ────────────────────────────────────────────────────
def mirror(card: dict[str, Any], origin: str, path: Path | None = None) -> None:
    """Insert or refresh the brain's copy of a producer's card."""
    card_id = str(card.get("id") or "")
    if not card_id or not origin:
        raise ValueError("a mirrored card needs an id and an origin")
    row = {k: card.get(k) for k in _MIRRORED}
    if not row.get("title") or not row.get("expires_at") or not row.get("created_at"):
        raise ValueError("a mirrored card needs title, created_at and expires_at")
    row["approve_argv"] = row.get("approve_argv") or "[]"  # never run here
    with ac._conn(path) as c:
        existing = c.execute("SELECT origin FROM cards WHERE id = ?", (card_id,)).fetchone()
        if existing is not None and existing["origin"] not in (None, origin):
            raise ValueError("this card belongs to another machine")
        cols = list(row) + ["origin", "decision"]
        vals = list(row.values()) + [origin, None]
        if existing is None:
            c.execute(
                f"INSERT INTO cards (id, state, {', '.join(cols)}) "
                f"VALUES (?, 'open', {', '.join('?' * len(cols))})",
                [card_id, *vals],
            )
        else:
            c.execute(
                f"UPDATE cards SET state = 'open', {', '.join(f'{k} = ?' for k in cols)} "
                "WHERE id = ?",
                [*vals, card_id],
            )


def decide(card_id: str, action: str, text: str = "", path: Path | None = None) -> None:
    """Record a press on a claimed mirror for its producer to carry out."""
    if action not in DECISIONS:
        raise ValueError(f"unknown decision {action!r}")
    payload = {"action": action, "text": text, "at": ac._iso(ac._now())}
    with ac._conn(path) as c:
        c.execute("UPDATE cards SET decision = ? WHERE id = ?", (json.dumps(payload), card_id))


def decisions(origin: str, path: Path | None = None) -> list[dict[str, Any]]:
    """Decided, unsettled cards owned by *origin* — oldest first."""
    with ac._conn(path) as c:
        rows = c.execute(
            "SELECT id, decision FROM cards WHERE origin = ? AND decision IS NOT NULL "
            "AND state = 'running' ORDER BY decided_at, id",
            (origin,),
        ).fetchall()
    out = []
    for row in rows:
        try:
            d = json.loads(row["decision"])
        except (TypeError, ValueError):
            continue
        if isinstance(d, dict) and d.get("action") in DECISIONS:
            out.append({"id": row["id"], "action": d["action"], "text": d.get("text") or ""})
    return out


def settle(card_id: str, origin: str, state: str, result: str,
           path: Path | None = None) -> None:
    """The producer's outcome lands on the mirror: final, or open again for a retry."""
    card = ac.get(card_id, path)
    if card is None or card.get("origin") != origin:
        raise ValueError("no such card from this machine")
    with ac._conn(path) as c:
        c.execute("UPDATE cards SET decision = NULL WHERE id = ?", (card_id,))
    if state == "open":
        ac.reopen(card_id, result, path)
    else:
        ac.finish(card_id, state, result, path)


# ── brain side: the routes ────────────────────────────────────────────────────
async def _json_body(request: Any) -> dict[str, Any]:
    try:
        raw = await request.json()
    except Exception:  # noqa: BLE001 — a bad body is a 400 below
        return {}
    return raw if isinstance(raw, dict) else {}


async def _answer(request: Any, fn: Any) -> Any:
    """Shared envelope. The caller's linked-device id IS the origin, so a machine can
    only ever register, see or settle its own cards."""
    from aiohttp import web

    origin = str(request.get("deck_brain_device") or "")
    if not origin:
        return web.json_response(
            {"ok": False, "error": "linked machines only", "code": "forbidden"}, status=403
        )
    try:
        data = fn(origin, await _json_body(request))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc), "code": "invalid"}, status=400)
    return web.json_response({"ok": True, "data": data})


def _do_register(origin: str, body: dict[str, Any]) -> dict[str, Any]:
    card = body.get("card")
    if not isinstance(card, dict):
        raise ValueError("card must be an object")
    mirror(card, origin)
    return {"id": card.get("id")}


def _do_settle(origin: str, body: dict[str, Any]) -> dict[str, Any]:
    state = str(body.get("state") or "")
    if state not in SETTLE_STATES:
        raise ValueError("state must be a card state")
    settle(str(body.get("id") or ""), origin, state, str(body.get("result") or "")[:2000])
    return {"id": body.get("id"), "state": state}


async def handle_register(request: Any) -> Any:
    return await _answer(request, _do_register)


async def handle_decisions(request: Any) -> Any:
    return await _answer(request, lambda origin, _body: decisions(origin))


async def handle_settle(request: Any) -> Any:
    return await _answer(request, _do_settle)


def register_routes(app: Any) -> None:
    """Mount the relay on the brain's gateway (module-gated, linked machines only)."""
    from navig.modules.gate import requires_module

    g = requires_module(ac.MODULE)
    app.router.add_post(f"{ROUTE_PREFIX}/register", g(handle_register))
    app.router.add_post(f"{ROUTE_PREFIX}/decisions", g(handle_decisions))
    app.router.add_post(f"{ROUTE_PREFIX}/settle", g(handle_settle))


# ── producer side: the client ─────────────────────────────────────────────────
class RelayUnavailable(RuntimeError):
    """The brain could not be asked. Nothing changed on either side."""


def _link() -> Any | None:
    """This machine's usable brain link, or None when it is the brain / unlinked."""
    try:
        from navig.brain.link import read_brain_link_state

        state = read_brain_link_state()
    except Exception:  # noqa: BLE001 — an unreadable link is "not linked" here
        return None
    return state.link if state.is_usable else None


def linked() -> bool:
    return _link() is not None


def _post(path: str, body: dict[str, Any]) -> Any:
    link = _link()
    if link is None:
        raise RelayUnavailable("this machine has no brain link")
    request = urllib.request.Request(
        link.url_for(f"{ROUTE_PREFIX}{path}"),
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {link.token}",
            "User-Agent": "navig-social-card-relay/1",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = str(json.loads(exc.read() or b"{}").get("error") or "")
        except Exception:  # noqa: BLE001
            pass
        if exc.code == 404:
            detail = detail or "the brain does not serve card relay yet (update it)"
        raise RelayUnavailable(f"{link.label}: HTTP {exc.code} {detail}".strip()) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RelayUnavailable(f"cannot reach {link.label}: {exc}") from exc
    try:
        envelope = json.loads(raw)
    except ValueError as exc:
        raise RelayUnavailable(f"{link.label} answered something that is not JSON") from exc
    if not isinstance(envelope, dict) or not envelope.get("ok"):
        raise RelayUnavailable(str((envelope or {}).get("error") or "refused"))
    return envelope.get("data")


def register_card(card_id: str, path: Path | None = None) -> bool:
    """Mirror one sent card to the brain. True when the brain took it."""
    card = ac.get(card_id, path)
    if card is None:
        return False
    row = dict(card)
    row["networks_json"] = json.dumps(row.pop("networks", None) or []) or None
    row.pop("queue", None)
    try:
        _post("/register", {"card": {"id": card_id, **{k: row.get(k) for k in _MIRRORED}}})
    except RelayUnavailable as exc:
        log.warning("card %s not registered with the brain: %s", card_id, exc)
        return False
    return True


def fetch_decisions() -> list[dict[str, Any]]:
    data = _post("/decisions", {})
    return [d for d in (data or []) if isinstance(d, dict) and d.get("id")]


def report(card_id: str, state: str, result: str) -> None:
    try:
        _post("/settle", {"id": card_id, "state": state, "result": result})
    except RelayUnavailable as exc:
        if state != "unknown" or "card state" not in str(exc):
            raise
        # An older brain has no "unknown": closed is the safe reading, never open.
        _post("/settle", {"id": card_id, "state": "failed", "result": f"outcome unknown: {result}"})


async def carry_out(decision: dict[str, Any], channel: Any,
                    path: Path | None = None) -> tuple[str, str]:
    """Run one brain-recorded decision on this machine. Returns (mirror state, result)."""
    card_id, action = str(decision["id"]), decision.get("action")
    if action == "publish":
        if (ac.get(card_id, path) or {}).get("state") == "unknown":
            # The mirror only offers Publish again after "Not there — review again".
            ac.reopen(card_id, "operator checked: not posted", path)
        ok, detail = await ac.publish(card_id, channel=channel, path=path)
    elif action == "skip":
        ok, detail = await ac.skip(card_id, channel=channel, path=path)
    elif action == "edit":
        ok, detail = await ac.edit_caption(card_id, str(decision.get("text") or ""),
                                           channel=channel, path=path)
    elif action == "regenerate":
        ok, detail = await ac.regenerate(card_id, channel=channel, path=path)
    else:
        return "open", f"unknown decision {action!r}"
    card = ac.get(card_id, path) or {}
    state = str(card.get("state") or "open")
    if state == "running":  # a local run that did not finish leaves the card retryable
        state = "open"
    return state, detail if ok else f"not done: {detail}"


def refresh_target(decision: dict[str, Any], state: str, result: str,
                   path: Path | None = None) -> str:
    """The id of the card the brain must re-read after *decision* ("" for none)."""
    card_id = str(decision["id"])
    if state == "superseded":
        return str((ac.get(card_id, path) or {}).get("superseded_by") or "")
    if (state == "open" and decision.get("action") in ("edit", "regenerate")
            and not result.startswith("not done")):
        return card_id  # edited in place: the mirror still shows the old caption
    return ""
