"""Presence plan — every account in a space's registry, joined with what NAVIG can do.

``roster.load_roster`` says which accounts the owner HAS; ``list_accounts`` says which
ones NAVIG holds a token for; the publisher registry says which platforms NAVIG can
post to at all. This module joins the three into one honest row per account:

    state        publishing | connectable | count-only | profile | dead
    next_step    the exact thing to do (a command, or why nothing can be done)

Pure: callers pass the connected-accounts map and publisher names in, so the join is
testable without a vault or network.
"""

from __future__ import annotations

from typing import Any

# registry platform name → navig-social provider name
_ALIASES = {"x": "twitter"}
# platforms with a publisher but posting only through a different verb/flow
_CONNECT_CMD = {
    "facebook": "navig social connect facebook",
    "instagram": "navig social connect instagram",
    "threads": "navig social connect threads",
    "linkedin": "navig social connect linkedin",
    "youtube": "navig social connect youtube",
    "pinterest": "navig social connect pinterest",
    "devto": "navig social connect devto",
}


def _norm(s: str) -> str:
    return (s or "").strip().lstrip("@").lower()


def _matches(account: dict[str, Any], connected: list[dict[str, Any]]) -> bool:
    """Is this registry account one of the connected ones? Match on handle/brand
    against the stored label/id (labels look like '@cybesis', 'Cybesis Studios')."""
    # handle + display name only — NOT brand: every account of a brand shares it,
    # so brand would mark the owner's personal profile as the connected Page.
    keys = {_norm(account.get("handle", "")), _norm(account.get("display_name", ""))} - {""}
    for c in connected:
        label = _norm(str(c.get("label") or ""))
        ident = _norm(str(c.get("id") or ""))
        words = {w for w in label.replace("(", " ").replace(")", " ").split() if w}
        if keys & ({label, ident} | {_norm(w) for w in words}):
            return True
        if any(k and k in label.replace(" ", "") for k in keys):
            return True
    return False


def plan_rows(
    accounts: list[dict[str, Any]],
    connected: dict[str, list[dict[str, Any]]],
    publishers: set[str],
) -> list[dict[str, Any]]:
    """One row per registry account (dead ones included, marked)."""
    rows: list[dict[str, Any]] = []
    # A platform with exactly one connected account and exactly one live registry
    # row is that account even when names differ ("Serio Mize" ↔ handle "smizez").
    live_per_platform: dict[str, int] = {}
    live_per_brand_platform: dict[tuple[str, str], int] = {}
    for a in accounts:
        if (a.get("snapshot_status") or "").lower() != "dead":
            p = _ALIASES.get(_norm(a.get("platform", "")), _norm(a.get("platform", "")))
            live_per_platform[p] = live_per_platform.get(p, 0) + 1
            bp = (_norm(a.get("brand", "")), p)
            live_per_brand_platform[bp] = live_per_brand_platform.get(bp, 0) + 1
    for a in accounts:
        platform = _norm(a.get("platform", ""))
        provider = _ALIASES.get(platform, platform)
        handle = a.get("handle") or ""
        row = {"brand": a.get("brand") or "", "platform": platform, "handle": handle,
               "url": a.get("url") or ""}
        if (a.get("snapshot_status") or "").lower() == "dead":
            row.update(state="dead", next_step="handle no longer resolves — remove or fix it in the registry")
        elif provider not in publishers:
            row.update(state="count-only",
                       next_step="no NAVIG publisher for this platform — follower counts only")
        elif provider == "telegram":
            row.update(state="publishing",
                       next_step="bot posts as the channel (bot must be a channel admin)")
        elif _matches(a, connected.get(provider, [])):
            row.update(state="publishing", next_step="ready")
        elif (live_per_brand_platform.get((_norm(a.get("brand", "")), provider)) == 1
              and any(_norm(str(c.get("label") or "")) == _norm(a.get("brand", ""))
                      for c in connected.get(provider, []))):
            # the connected account is NAMED after this brand ("SCHEMA" ↔ brand
            # schema) and the brand has just this one account here
            row.update(state="publishing", next_step="ready")
        elif len(connected.get(provider, [])) == 1 and live_per_platform.get(provider) == 1:
            only = connected[provider][0].get("label") or "the connected account"
            row.update(state="publishing", next_step=f"ready (the only {provider} account: {only})")
        elif provider == "facebook":
            # The Graph API publishes to Pages only. The registry can't tell a Page
            # from a personal profile, so say both outcomes honestly.
            row.update(state="profile",
                       next_step="if this is a Page you manage: navig social connect facebook "
                                 "(adds it); a personal profile can't be published to")
        else:
            hint = _CONNECT_CMD.get(provider, f"navig social connect {provider}")
            if provider == "instagram":
                hint += "  (needs a Business account linked to a Facebook Page you manage)"
            elif provider == "youtube":
                hint += "  (once per channel — pick it in Google's chooser)"
            row.update(state="connectable", next_step=hint)
        rows.append(row)
    return rows
