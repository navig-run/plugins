"""Classify vault items — who issued a secret, which website, which category.

Organisation is METADATA ONLY: ``category``, ``issuer``, ``website``, ``tags`` and,
for items that have none, a display ``label``. The secret value is read in memory
only to match its *shape* (prefix / length / charset) and is never returned —
``hint()`` exposes at most 4 characters, and only for values of 16+ characters.

Two rule tables, checked in order:
  1. value-shape rules (prefix → issuer): ``EAA`` is Meta, ``ya29.`` Google OAuth …
  2. storage-path / provider rules (``host/*`` → hosts, ``web-session/*`` → sessions …)
A value rule wins over a path rule only for issuer/website; the category always
comes from whichever rule matched first in table order.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

CATEGORIES = ("ai", "search", "social", "messaging", "infra", "payments", "devtools",
              "internal", "hosts", "logins", "sessions", "personal", "other")


@dataclass(frozen=True)
class Guess:
    category: str
    issuer: str
    website: str
    tags: tuple[str, ...] = field(default_factory=tuple)


# (compiled value regex, Guess) — the value is the decrypted secret string.
_VALUE_RULES: list[tuple[re.Pattern[str], Guess]] = [
    (re.compile(r"^sk-or-v1-"), Guess("ai", "OpenRouter", "openrouter.ai")),
    (re.compile(r"^sk-ant-"), Guess("ai", "Anthropic", "console.anthropic.com")),
    (re.compile(r"^sk-proj-|^sk-svcacct-"), Guess("ai", "OpenAI", "platform.openai.com")),
    (re.compile(r"^xai-"), Guess("ai", "xAI", "console.x.ai")),
    (re.compile(r"^gsk_"), Guess("ai", "Groq", "console.groq.com")),
    (re.compile(r"^nvapi-"), Guess("ai", "NVIDIA", "build.nvidia.com")),
    (re.compile(r"^hf_"), Guess("ai", "Hugging Face", "huggingface.co")),
    (re.compile(r"^r8_"), Guess("ai", "Replicate", "replicate.com")),
    (re.compile(r"^sk_[0-9a-f]{40,}$"), Guess("ai", "ElevenLabs", "elevenlabs.io")),
    (re.compile(r"^tvly-"), Guess("search", "Tavily", "tavily.com")),
    (re.compile(r"^BSA"), Guess("search", "Brave Search", "api-dashboard.search.brave.com")),
    (re.compile(r"^EAA"), Guess("social", "Meta (Graph API)", "developers.facebook.com")),
    (re.compile(r"^ya29\."), Guess("social", "Google OAuth (access token)", "console.cloud.google.com")),
    (re.compile(r"^1//"), Guess("social", "Google OAuth (refresh token)", "console.cloud.google.com")),
    (re.compile(r"^GOCSPX-"), Guess("social", "Google OAuth client secret", "console.cloud.google.com")),
    (re.compile(r"^AIza"), Guess("devtools", "Google API key", "console.cloud.google.com")),
    (re.compile(r"^AQ[A-Za-z0-9_-]{20,}"), Guess("social", "LinkedIn OAuth", "linkedin.com/developers")),
    (re.compile(r"^WPL_AP"), Guess("social", "LinkedIn app secret", "linkedin.com/developers")),
    (re.compile(r"^\d{6,12}:AA[A-Za-z0-9_-]{30,}$"), Guess("messaging", "Telegram bot (BotFather)", "t.me/BotFather")),
    (re.compile(r"^[A-Za-z0-9_-]{24,28}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}$"),
     Guess("messaging", "Discord bot", "discord.com/developers")),
    (re.compile(r"^gh[opsu]_|^github_pat_"), Guess("devtools", "GitHub", "github.com/settings/tokens")),
    (re.compile(r"^pypi-"), Guess("devtools", "PyPI", "pypi.org/manage/account")),
    (re.compile(r"^cf(ut|oa|or)_"), Guess("infra", "Cloudflare", "dash.cloudflare.com")),
    (re.compile(r"^sk_(live|org)_"), Guess("payments", "Stripe (live)", "dashboard.stripe.com")),
    (re.compile(r"^sk_test_"), Guess("payments", "Stripe (test)", "dashboard.stripe.com/test")),
    (re.compile(r"^AC[0-9a-f]{32}$"), Guess("messaging", "Twilio account SID", "console.twilio.com")),
    (re.compile(r"^MG[0-9a-f]{32}$"), Guess("messaging", "Twilio messaging service", "console.twilio.com")),
    (re.compile(r"^-----BEGIN|^MC4C|^MIIE"), Guess("internal", "Private key", "")),
]

# (storage-path / provider regex, Guess) — matched against "label provider".
_PATH_RULES: list[tuple[re.Pattern[str], Guess]] = [
    (re.compile(r"^host/"), Guess("hosts", "Server credential", "")),
    (re.compile(r"^web-session/"), Guess("sessions", "Browser session cookie", "")),
    (re.compile(r"^web/"), Guess("logins", "Website login", "")),
    (re.compile(r"^connection/claude-max/"), Guess("ai", "Anthropic (Claude Max OAuth)", "claude.ai")),
    (re.compile(r"^connection/openai-compat/"), Guess("ai", "OpenAI-compatible endpoint", "")),
    (re.compile(r"^(openai|openrouter|xai|groq|nvidia|google_ai|mimo|huggingface|replicate|"
                r"recraft|elevenlabs|deepgram)\b"), Guess("ai", "", "")),
    (re.compile(r"^(apollo|brave|hunter|serpapi|tavily|google_maps)\b"), Guess("search", "", "")),
    (re.compile(r"^(facebook|instagram|threads|linkedin|pinterest|youtube|devto|google/oauth)\b"),
     Guess("social", "", "")),
    (re.compile(r"^(telegram|discord|twilio|pushover|gmail_imap)"), Guess("messaging", "", "")),
    (re.compile(r"^(cloudflare|hetzner|partner_center|mailroom)"), Guess("infra", "", "")),
    (re.compile(r"^stripe"), Guess("payments", "Stripe", "dashboard.stripe.com")),
    (re.compile(r"^(github_token|pypi|tauri)"), Guess("devtools", "", "")),
    (re.compile(r"^(navig|schema|breach/)"), Guess("internal", "", "")),
    (re.compile(r"^my_"), Guess("personal", "Personal info", "")),
    (re.compile(r"^(ztest|test)"), Guess("other", "Test value", "", ("test",))),
]

# Website + issuer for providers when no value rule fired.
_PROVIDER_SITES = {
    "openai": ("OpenAI", "platform.openai.com"), "openrouter": ("OpenRouter", "openrouter.ai"),
    "mimo": ("Xiaomi MiMo", "platform.xiaomimimo.com"), "recraft": ("Recraft", "recraft.ai"),
    "deepgram": ("Deepgram", "console.deepgram.com"), "apollo": ("Apollo", "apollo.io"),
    "hunter": ("Hunter", "hunter.io"), "serpapi": ("SerpApi", "serpapi.com"),
    "devto": ("DEV (dev.to)", "dev.to/settings/extensions"),
    "pinterest": ("Pinterest", "developers.pinterest.com"),
    "hetzner": ("Hetzner Cloud", "console.hetzner.cloud"),
    "pushover": ("Pushover", "pushover.net"), "twilio": ("Twilio", "console.twilio.com"),
    "gmail_imap": ("Google (Gmail app password)", "myaccount.google.com/apppasswords"),
    "partner_center": ("Microsoft Partner Center", "partner.microsoft.com"),
    "tauri": ("Tauri updater", "tauri.app"), "breach": ("Breach check", ""),
    "instagram": ("Meta (Instagram)", "developers.facebook.com"),
    "threads": ("Meta (Threads)", "developers.facebook.com"),
    "facebook": ("Meta (Facebook)", "developers.facebook.com"),
    "youtube": ("Google (YouTube)", "console.cloud.google.com"),
    "linkedin": ("LinkedIn", "linkedin.com/developers"),
    "telegram": ("Telegram", "my.telegram.org"), "discord": ("Discord", "discord.com/developers"),
    "cloudflare": ("Cloudflare", "dash.cloudflare.com"), "github_token": ("GitHub", "github.com"),
    "pypi": ("PyPI", "pypi.org"), "navig": ("NAVIG", "navig.run"), "schema": ("SCHEMA", ""),
}

# Never shape-match these (personal / login data): no value is read for them.
_SENSITIVE_PATH = re.compile(r"^(web/|web-session/|host/|my_|gmail_imap|telegram_user_session|"
                             r"telegram_user_2fa|tauri/.*password|schema_backup_crypt)")


def is_sensitive(label: str) -> bool:
    return bool(_SENSITIVE_PATH.match(label or ""))


_VALUE_KEYS = ("api_key", "token", "access_token", "bot_token", "key", "secret",
               "client_secret", "app_secret", "refresh_token", "value")


def value_of(payload: bytes | None) -> str | None:
    """The secret string to shape-match: a raw payload, or the main field of a JSON one."""
    if not payload:
        return None
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    stripped = text.strip()
    if stripped.startswith("{"):
        import json

        try:
            data = json.loads(stripped)
        except ValueError:
            return stripped
        if isinstance(data, dict):
            for k in _VALUE_KEYS:
                if isinstance(data.get(k), str) and data[k]:
                    return data[k]
            for v in data.values():
                if isinstance(v, str) and v:
                    return v
        return None
    return stripped


def hint(value: str | None) -> str:
    """At most 4 leading characters, only for values of 16+ characters."""
    if not value or len(value) < 16:
        return ""
    return value[:4] + "…"


def _value_guess(value: str | None) -> Guess | None:
    if not value:
        return None
    v = value.strip()
    for rx, g in _VALUE_RULES:
        if rx.search(v):
            return g
    return None


def _path_guess(label: str, provider: str) -> Guess | None:
    # `\b` treats "_" as a word char, so "google/oauth_client_id" never matched
    # `google/oauth\b`: match path rules on a "_"→" " normalised key instead.
    key = f"{label} {provider or ''}".strip().lower().replace("_", " ")
    prov = (provider or "").lower().replace("_", " ")
    for rx, g in _PATH_RULES:
        pat = re.compile(rx.pattern.replace("_", " "))
        if pat.search(key) or (prov and pat.search(prov)):
            return g
    return None


def _root(label: str, provider: str) -> str:
    base = (provider or label or "").lower()
    return re.split(r"[/_@]", base, maxsplit=1)[0] if base else ""


def classify(label: str, provider: str | None, value: str | None) -> dict[str, Any]:
    """Proposed organisation for one item. ``value`` may be None (sensitive / unread)."""
    provider = provider or ""
    vg = None if is_sensitive(label) else _value_guess(value)
    pg = _path_guess(label, provider)
    category = (pg.category if pg else (vg.category if vg else "other"))
    issuer = (vg.issuer if vg else "") or (pg.issuer if pg else "")
    website = (vg.website if vg else "") or (pg.website if pg else "")
    root = _root(label, provider)
    for name, (iss, site) in _PROVIDER_SITES.items():
        if root == name or label.lower().startswith(name):
            issuer = issuer or iss
            website = website or site
            break
    tags = list((pg.tags if pg else ()) + (vg.tags if vg else ()))
    return {"category": category, "issuer": issuer, "website": website, "tags": tags}


# Product names for the first segment of a storage path (display only).
_PRODUCT = {
    "google": "Google", "google_ai": "Google AI Studio", "google_maps": "Google Maps",
    "youtube": "YouTube", "facebook": "Facebook", "instagram": "Instagram",
    "threads": "Threads", "linkedin": "LinkedIn", "pinterest": "Pinterest",
    "devto": "DEV", "telegram": "Telegram", "telegram_user": "Telegram user API",
    "discord": "Discord", "twilio": "Twilio", "pushover": "Pushover", "groq": "Groq",
    "openai": "OpenAI", "cloudflare": "Cloudflare", "mailroom": "Mailroom",
    "pypi": "PyPI", "schema": "SCHEMA", "stripe": "Stripe",
    "breach": "Breach monitor", "tauri": "Tauri", "github": "GitHub",
}


def _words(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("_", " ").replace("-", " ").replace(".", " ")).strip()


def suggest_label(label: str, guess: dict[str, Any]) -> str:
    """A readable, unique-by-construction display name: '<Product> — <field>'.

    Built from the storage path (which is unique), so two items never get the
    same name: telegram_user_api_id → 'Telegram user API — api id'.
    """
    if label.startswith("host/"):
        _, host, *rest = label.split("/")
        return f"Server {host} — {_words(' '.join(rest))}"
    if label.startswith("web-session/"):
        _, site, *who = label.split("/")
        return f"Session cookie — {site} ({'/'.join(who) or 'default'})"
    if label.startswith("web/"):
        _, site, *who = label.split("/")
        return f"Website login — {site} ({'/'.join(who) or 'default'})"
    if label.startswith("connection/"):
        _, kind, cid = (label.split("/") + ["", ""])[:3]
        kind_name = {"claude-max": "Claude Max", "openai-compat": "OpenAI-compatible"}.get(kind, kind)
        return f"{kind_name} connection {cid[:8]}"
    if "@" in label:  # multi-account slot: provider@account-id
        prov, acct = label.split("@", 1)
        return f"{_PRODUCT.get(prov, prov.title())} token (account {acct})"
    if "/" in label:
        root, tail = label.split("/", 1)
    else:
        # longest known product prefix of an underscore name: telegram_user_api_id
        root = next((p for p in sorted(_PRODUCT, key=len, reverse=True)
                     if label == p or label.startswith(p + "_")), label)
        tail = label[len(root):].lstrip("_")
    product = _PRODUCT.get(root, guess.get("issuer") or root.title())
    return f"{product} — {_words(tail)}" if tail else product


def plan_items(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Proposed metadata for every item.

    ``records``: ``{"id", "label", "provider", "metadata", "value"}`` where
    ``value`` is the shape-match string (None when sensitive / unreadable). Returns
    one row per item with ``changes`` = only the metadata keys that would be set —
    existing names, categories, issuers and websites are never overwritten; tags
    are merged. Values never leave this function (only ``hint``).
    """
    import hashlib

    # duplicate detection by digest — the values themselves are not kept
    by_digest: dict[str, list[str]] = {}
    for r in records:
        v = r.get("value")
        if v and len(v) >= 8:
            by_digest.setdefault(hashlib.sha256(v.encode()).hexdigest(), []).append(r["label"])

    out: list[dict[str, Any]] = []
    for r in records:
        label, meta = r["label"], dict(r.get("metadata") or {})
        g = classify(label, r.get("provider"), r.get("value"))
        tags = list(dict.fromkeys(list(meta.get("tags") or []) + g["tags"]))
        v = r.get("value")
        if v and len(v) >= 8:
            twins = [x for x in by_digest[hashlib.sha256(v.encode()).hexdigest()] if x != label]
            for t in twins:
                tag = f"duplicate-of:{t}"
                if tag not in tags:
                    tags.append(tag)
        changes: dict[str, Any] = {}
        if not meta.get("label"):
            changes["label"] = suggest_label(label, g)
        for k in ("category", "issuer", "website"):
            if not meta.get(k) and g.get(k):
                changes[k] = g[k]
        if tags != list(meta.get("tags") or []):
            changes["tags"] = tags
        out.append({
            "id": r.get("id"), "label": label, "provider": r.get("provider") or "",
            "name": meta.get("label") or changes.get("label", ""),
            "category": meta.get("category") or g["category"],
            "issuer": meta.get("issuer") or g["issuer"],
            "website": meta.get("website") or g["website"],
            "tags": tags, "hint": hint(v), "changes": changes,
        })
    return out
