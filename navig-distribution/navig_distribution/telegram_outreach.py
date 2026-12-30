"""Telegram outreach — a reviewed queue for group and channel posts.

The shape is deliberately not Telegram-specific:

    target      where a project may post (a group, a channel, or a website)
    draft       one message for one target, awaiting the owner's decision
    approval    the owner's yes in NAVIG, bound to the rendered words
    gate        the safety rules a post must pass before the transport sees it
    journal     every post, its message id and whether it is still live

The transport is the owner's **own Telegram user session** (MTProto), never a
bot: a bot cannot post into a group it was not added to, and a user session can
send to Saved Messages so the drafts land where the owner already reads. The
session and api credentials are resolved lazily — ``navig.telegram`` (vault) when
that engine is installed, otherwise ``account.session_path`` plus
``NAVIG_TG_API_ID`` / ``NAVIG_TG_API_HASH``. Nothing here imports Telethon at
module import time, so the module is importable on a machine without it.

A website target shares the same queue, approval and journal; only the last
step differs (the operator submits it and records the public URL), which is why
:func:`post_approved` returns a manual package instead of pretending to send.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import inspect
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import urls

logger = logging.getLogger(__name__)

#: Destination kinds the queue understands. A group and a channel are both
#: Telegram chats; a website is the manual transport.
KINDS = ("telegram_group", "telegram_channel", "website")
TELEGRAM_KINDS = {"telegram_group", "telegram_channel"}

#: Draft lifecycle. ``failed`` keeps the draft so a retry is one command away.
DRAFT_STATES = ("draft", "sent_for_review", "approved", "rejected", "posted", "failed")

#: Telegram's own cap; a longer body is refused by the server, so warn first.
MAX_MESSAGE_CHARS = 4096

DEFAULT_DAILY_LIMIT = 5
DEFAULT_SPACING_MIN = 5
DEFAULT_SPACING_MAX = 10
DEFAULT_COOLDOWN_DAYS = 30

#: A person, not a chat. Reaching someone directly is the one destination this
#: queue deliberately could not express until now: a group is a room whose rules
#: are public, a person is someone whose consent has to be recorded. Only an
#: ``opted_in`` lead may receive a message, and only one a day.
USER_KIND = "telegram_user"
USER_KINDS = {"telegram_user", "user", "private"}
#: Every kind whose meaning is "somebody reads this", as opposed to a website.
MESSAGING_KINDS = TELEGRAM_KINDS | USER_KINDS
CONSENT_STATES = {"opted_in", "declined", "unknown"}
DEFAULT_LEAD_DAILY_LIMIT = 1

WARMUP_DAYS = 3
WARMUP_DAILY_LIMIT = 2
CROSS_ACCOUNT_WINDOW = timedelta(hours=1)

#: Non-secret settings + the queues. One file keeps the approval, the post and
#: its journal entry in a single atomic write.
DEFAULTS: dict[str, Any] = {
    "version": 1,
    "review_chat": "me",
    "dry_run": False,
    "accounts": [],
    "targets": [],
    "drafts": [],
    "posts": [],
}

_CONFIG_ENV = "NAVIG_DISTRIBUTION_TELEGRAM_CONFIG"

_TME_RE = re.compile(
    r"^https?://(?:www\.)?(?:t|telegram)\.me/(?:s/)?([A-Za-z0-9_]+)/?(?:\?.*)?$"
)
_URL_RE = re.compile(r"https?://[^\s<>\)\]]+")
_PLACEHOLDER_RE = re.compile(r"\{(project|url|group_link)\}")
_NUMERIC_RE = re.compile(r"-?\d+")
_USERNAME_RE = re.compile(r"[A-Za-z0-9_]{4,}")


class OutreachError(ValueError):
    """A configuration or queue problem the operator can fix."""


class TelegramError(RuntimeError):
    """Transport failure that the CLI can report without a traceback."""


class TelegramUnavailable(TelegramError):
    """Telethon or the owner's session is not available."""


class TelegramNotLoggedIn(TelegramError):
    """A session exists but is not authorized."""


# ── small utilities ──────────────────────────────────────────────────────────


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_dt(value: Any) -> datetime | None:
    """Parse an ISO instant or a date, tolerant of ``Z`` and naive values."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value).strip().replace("Z", "+00:00")
    for candidate in (raw, raw[:10]):
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _day(value: Any) -> str:
    parsed = _as_dt(value)
    return parsed.date().isoformat() if parsed else ""


def _run_sync(coro: Any) -> Any:
    """Run a coroutine from sync code, whether or not a loop is already running.

    The CLI and the tests drive this module synchronously; Telethon is async. The
    executor is not a ``with`` block (its exit joins the worker and defeats the
    timeout), and the coroutine is bounded so a hung transport fails a command
    instead of hanging a terminal.
    """

    def bounded() -> Any:
        return asyncio.run(asyncio.wait_for(coro, timeout=120))

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return bounded()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(bounded).result(timeout=140)
    finally:
        pool.shutdown(wait=False)


def _call(target: Any, method: str, *args: Any, **kwargs: Any) -> Any:
    """Call a transport method, sync (a fake session) or async (Telethon)."""
    result = getattr(target, method)(*args, **kwargs)
    if inspect.isawaitable(result):
        return _run_sync(result)
    return result


def _safe_error(exc: BaseException) -> str:
    """A transport error, redacted and bounded before it is journalled."""
    text = f"{type(exc).__name__}: {exc}"
    try:
        from .content import redact

        text = redact(text)
    except Exception:  # noqa: BLE001 — redaction is best-effort, never fatal
        logger.debug("outreach: error redaction unavailable", exc_info=True)
    return text[:400]


def content_hash(text: str) -> str:
    """Hash the words, ignoring whitespace noise — the duplicate key."""
    normalised = " ".join(str(text or "").split())
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


def _first_url(text: str) -> str:
    match = _URL_RE.search(str(text or ""))
    return match.group(0).rstrip(".,;:") if match else ""


def canonical_url(text: str) -> str:
    """The promoted link in a message, in its duplicate-comparison form."""
    raw = _first_url(text)
    if not raw:
        return ""
    try:
        return urls.canonical_key(raw)
    except urls.UrlError:
        return raw


# ── config file ──────────────────────────────────────────────────────────────


def config_path(path: str | Path | None = None) -> Path:
    """Explicit path → env override → ``<data dir>/distribution/telegram.json``."""
    if path is not None:
        return Path(path)
    override = os.environ.get(_CONFIG_ENV)
    if override:
        return Path(override)
    from navig.platform import paths

    return paths.data_dir() / "distribution" / "telegram.json"


def default_config() -> dict[str, Any]:
    return json.loads(json.dumps(DEFAULTS))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(temporary, path)


def _normalise_account(account: dict[str, Any]) -> dict[str, Any]:
    row = dict(account)
    row.setdefault("name", "")
    row.setdefault("session_path", "")
    api_id = row.get("api_id")
    if isinstance(api_id, str) and api_id.strip().isdigit():
        api_id = int(api_id)
    row["api_id"] = api_id
    row.setdefault("api_hash", None)
    row.setdefault("daily_limit", DEFAULT_DAILY_LIMIT)
    row.setdefault("spacing_min_minutes", DEFAULT_SPACING_MIN)
    row.setdefault("spacing_max_minutes", DEFAULT_SPACING_MAX)
    row.setdefault("warmup", True)
    row.setdefault("enabled", True)
    row.setdefault("created_at", _iso(_now()))
    return row


def _normalise_target(target: dict[str, Any]) -> dict[str, Any]:
    row = dict(target)
    row.setdefault("id", "")
    row.setdefault("project_id", "")
    row.setdefault("target", "")
    row.setdefault("kind", "telegram_group")
    row.setdefault("title", "")
    row.setdefault("language", "ru")
    row.setdefault("rules_note", "")
    row.setdefault("daily_limit", None)
    row.setdefault("cooldown_days", DEFAULT_COOLDOWN_DAYS)
    row.setdefault("enabled", True)
    row.setdefault("last_error", None)
    row.setdefault("created_at", _iso(_now()))
    return row


def _normalise_draft(draft: dict[str, Any]) -> dict[str, Any]:
    row = dict(draft)
    row.setdefault("variant_key", "")
    row.setdefault("state", "draft")
    row.setdefault("reviewer_note", None)
    row.setdefault("review_chat", None)
    row.setdefault("review_message_id", None)
    row.setdefault("content_hash", content_hash(row.get("body") or ""))
    row.setdefault("created_at", _iso(_now()))
    row.setdefault("updated_at", row["created_at"])
    return row


def _fill_rows(config: dict[str, Any], key: str, normalise: Any) -> None:
    """Normalise registry rows **in place**, so callers' references stay valid."""
    rows = config.get(key)
    if not isinstance(rows, list):
        config[key] = []
        return
    kept: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        filled = normalise(row)
        row.clear()
        row.update(filled)
        kept.append(row)
    config[key] = kept


def _apply_defaults(config: dict[str, Any]) -> dict[str, Any]:
    """Fill missing keys in place (a partial or older file keeps working)."""
    for key, value in DEFAULTS.items():
        if key not in config:
            config[key] = json.loads(json.dumps(value))
    _fill_rows(config, "accounts", _normalise_account)
    _fill_rows(config, "targets", _normalise_target)
    _fill_rows(config, "drafts", _normalise_draft)
    _fill_rows(config, "posts", dict)
    return config


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load the state file, creating it with defaults on first use.

    A corrupt file is **not** silently replaced — a failed read must never
    become a destructive write. The operator is told which file to repair.
    """
    target = config_path(path)
    if not target.exists():
        config = default_config()
        _write_json(target, config)
        return _apply_defaults(config)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OutreachError(
            f"cannot read {target}: {exc}. Fix or move the file; it was left untouched."
        ) from exc
    if not isinstance(raw, dict):
        raise OutreachError(f"{target} must contain a JSON object")
    return _apply_defaults(raw)


def _load(
    config: dict[str, Any] | None, path: str | Path | None
) -> tuple[dict[str, Any], Path]:
    target = config_path(path)
    if config is None:
        return load_config(target), target
    return _apply_defaults(config), target


def _save(config: dict[str, Any], path: Path) -> None:
    _write_json(path, config)


# ── registry lookups ─────────────────────────────────────────────────────────


def _unique_match(rows: list[dict[str, Any]], needle: str, key: str) -> dict[str, Any] | None:
    needle = str(needle or "").strip()
    if not needle:
        return None
    for row in rows:
        if str(row.get(key)) == needle:
            return row
    prefixed = [row for row in rows if str(row.get(key)).startswith(needle)]
    return prefixed[0] if len(prefixed) == 1 else None


def find_account(config: dict[str, Any], name: str) -> dict[str, Any] | None:
    return _unique_match(config.get("accounts") or [], name, "name")


def find_target(config: dict[str, Any], target_id: str) -> dict[str, Any] | None:
    rows = config.get("targets") or []
    found = _unique_match(rows, target_id, "id")
    if found:
        return found
    for row in rows:
        if str(row.get("target") or "").lower() == str(target_id or "").lower():
            return row
    return None


def find_draft(config: dict[str, Any], draft_id: str) -> dict[str, Any] | None:
    return _unique_match(config.get("drafts") or [], draft_id, "id")


def _require_draft(config: dict[str, Any], draft_id: str) -> dict[str, Any]:
    draft = find_draft(config, draft_id)
    if draft is None:
        raise OutreachError(f"no draft matches '{draft_id}'")
    return draft


def _require_target(config: dict[str, Any], target_id: str) -> dict[str, Any]:
    target = find_target(config, target_id)
    if target is None:
        raise OutreachError(f"no target matches '{target_id}'")
    return target


def _pick_account(config: dict[str, Any], name: str | None = None) -> dict[str, Any]:
    if name:
        account = find_account(config, name)
        if account is None:
            raise OutreachError(f"no account named '{name}'")
        return account
    for account in config.get("accounts") or []:
        if account.get("enabled", True):
            return account
    raise OutreachError("no enabled Telegram account; add one with `telegram accounts --add`")


def _account_for_gate(config: dict[str, Any], name: str | None,
                      target: dict[str, Any]) -> dict[str, Any]:
    """A website needs no Telegram account; everything else does."""
    try:
        return _pick_account(config, name)
    except OutreachError:
        if str(target.get("kind")) != "website":
            raise
        return _normalise_account({"name": "manual", "daily_limit": 9999, "warmup": False})


def list_accounts(config: dict[str, Any] | None = None, *,
                  path: str | Path | None = None) -> list[dict[str, Any]]:
    cfg, _ = _load(config, path)
    return cfg.get("accounts") or []


def add_account(
    name: str,
    *,
    session_path: str = "",
    api_id: int | None = None,
    api_hash: str | None = None,
    daily_limit: int = DEFAULT_DAILY_LIMIT,
    spacing_min_minutes: int = DEFAULT_SPACING_MIN,
    spacing_max_minutes: int = DEFAULT_SPACING_MAX,
    warmup: bool = True,
    enabled: bool = True,
    created_at: str | None = None,
    config: dict[str, Any] | None = None,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """Add an account, or update one with the same name (created_at preserved)."""
    name = str(name or "").strip()
    if not name:
        raise OutreachError("an account needs a name")
    if spacing_min_minutes < 0 or spacing_max_minutes < spacing_min_minutes:
        raise OutreachError("spacing must satisfy 0 <= min <= max (minutes)")
    if daily_limit < 1:
        raise OutreachError("daily_limit must be at least 1")
    cfg, resolved = _load(config, path)
    existing = find_account(cfg, name)
    row = {
        "name": name,
        "session_path": str(session_path or (existing or {}).get("session_path") or ""),
        "api_id": api_id if api_id is not None else (existing or {}).get("api_id"),
        "api_hash": api_hash or (existing or {}).get("api_hash"),
        "daily_limit": int(daily_limit),
        "spacing_min_minutes": int(spacing_min_minutes),
        "spacing_max_minutes": int(spacing_max_minutes),
        "warmup": bool(warmup),
        "enabled": bool(enabled),
        "created_at": created_at
        or (existing or {}).get("created_at")
        or _iso(_now()),
    }
    if existing is not None:
        existing.update(row)
        saved = existing
    else:
        cfg["accounts"].append(_normalise_account(row))
        saved = cfg["accounts"][-1]
    _save(cfg, resolved)
    return dict(saved)


def set_account_enabled(name: str, enabled: bool, *, config: dict[str, Any] | None = None,
                        path: str | Path | None = None) -> dict[str, Any]:
    cfg, resolved = _load(config, path)
    account = find_account(cfg, name)
    if account is None:
        raise OutreachError(f"no account named '{name}'")
    account["enabled"] = bool(enabled)
    _save(cfg, resolved)
    return dict(account)


def _positive_id(raw: str) -> bool:
    """A numeric id with no sign: Telegram's shorthand for a user, not a chat."""
    return bool(re.fullmatch(r"\d+", str(raw or "")))


def normalise_target(target: str, kind: str = "telegram_group") -> str:
    """Canonical chat form: ``@username`` or a numeric id; websites stay URLs."""
    raw = str(target or "").strip()
    if not raw:
        raise OutreachError("a target is required")
    if str(kind) == "website":
        if not raw.startswith(("http://", "https://")):
            raise OutreachError("a website target must be an absolute http(s) URL")
        try:
            return urls.normalize_url(raw)
        except urls.UrlError as exc:
            raise OutreachError(str(exc)) from exc
    if not str(kind).startswith("telegram"):
        return raw
    match = _TME_RE.match(raw)
    if match:
        return "@" + match.group(1).lower()
    if raw.startswith("t.me/") or raw.startswith("telegram.me/"):
        name = raw.split("/", 1)[1].split("?")[0].strip("/")
        if not _USERNAME_RE.fullmatch(name):
            raise OutreachError(f"'{target}' is not a Telegram username")
        return "@" + name.lower()
    if raw.startswith("@"):
        name = raw[1:]
        if not _USERNAME_RE.fullmatch(name):
            raise OutreachError(f"'{target}' is not a Telegram username")
        return "@" + name.lower()
    if _NUMERIC_RE.fullmatch(raw):
        return raw
    if _USERNAME_RE.fullmatch(raw):
        return "@" + raw.lower()
    raise OutreachError(f"'{target}' is neither a @username, a numeric chat id nor a t.me link")


def target_id_for(project_id: str, normalised: str) -> str:
    """Deterministic id: re-adding the same project+chat updates, never duplicates."""
    raw = f"{project_id}|{normalised}"
    return "target-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]


def add_target(
    project_id: str,
    target: str,
    *,
    kind: str = "telegram_group",
    title: str = "",
    language: str = "ru",
    rules_note: str = "",
    daily_limit: int | None = None,
    cooldown_days: int = DEFAULT_COOLDOWN_DAYS,
    enabled: bool = True,
    consent: str = "unknown",
    consent_source: str = "",
    campaign_kind: str = "",
    config: dict[str, Any] | None = None,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """Register (or update) one destination for a project.

    A ``telegram_user`` target is a **lead**: a person, not a room. It carries the
    consent that authorises the message, because the queue must never infer it
    from a phone number it happens to have.
    """
    project_id = str(project_id or "").strip()
    if not project_id:
        raise OutreachError("a target needs a project id")
    kind = str(kind or "").strip()
    if not kind:
        raise OutreachError("a target needs a kind")
    if language not in {"ru", "en"}:
        raise OutreachError("language must be 'ru' or 'en'")
    if daily_limit is not None and int(daily_limit) < 1:
        raise OutreachError("daily_limit must be at least 1")
    if int(cooldown_days) < 0:
        raise OutreachError("cooldown_days cannot be negative")
    consent = str(consent or "unknown").strip().lower()
    if consent not in CONSENT_STATES:
        raise OutreachError(
            "consent must be one of: " + ", ".join(sorted(CONSENT_STATES)))
    if consent == "opted_in" and not str(consent_source or "").strip():
        raise OutreachError(
            "recording an opt-in needs its evidence in consent_source "
            "(the chat and message that granted it)")

    normalised = normalise_target(target, kind)
    cfg, resolved = _load(config, path)
    identifier = target_id_for(project_id, normalised)
    existing = find_target(cfg, identifier)
    previous = existing or {}
    now_iso = _iso(_now())
    consent_changed = existing is not None and previous.get("consent") != consent
    consent_at = now_iso if consent_changed or not previous.get("consent_at") \
        else previous["consent_at"]
    consent_changed_at = now_iso if consent_changed else previous.get("consent_changed_at")

    row = {
        "id": identifier,
        "project_id": project_id,
        "target": normalised,
        "kind": kind,
        "title": str(title or ""),
        "language": language,
        "rules_note": str(rules_note or ""),
        "daily_limit": None if daily_limit is None else int(daily_limit),
        "cooldown_days": int(cooldown_days),
        "enabled": bool(enabled),
        "consent": consent,
        "consent_source": str(consent_source or ""),
        "campaign_kind": str(campaign_kind or "").strip().lower(),
        "consent_at": consent_at,
        "consent_changed_at": consent_changed_at,
        "last_error": (existing or {}).get("last_error"),
        "created_at": (existing or {}).get("created_at") or _iso(_now()),
    }
    if existing is not None:
        existing.update(row)
        saved = existing
    else:
        cfg["targets"].append(_normalise_target(row))
        saved = cfg["targets"][-1]
    _save(cfg, resolved)
    return dict(saved)


def set_target_enabled(target_id: str, enabled: bool, *,
                       config: dict[str, Any] | None = None,
                       path: str | Path | None = None) -> dict[str, Any]:
    cfg, resolved = _load(config, path)
    target = _require_target(cfg, target_id)
    target["enabled"] = bool(enabled)
    _save(cfg, resolved)
    return dict(target)


def list_targets(config: dict[str, Any] | None = None, project_id: str | None = None, *,
                 path: str | Path | None = None) -> list[dict[str, Any]]:
    cfg, _ = _load(config, path)
    rows = cfg.get("targets") or []
    if project_id:
        rows = [row for row in rows if row.get("project_id") == project_id]
    return rows


def list_leads(config: dict[str, Any] | None = None, project_id: str | None = None, *,
               path: str | Path | None = None) -> list[dict[str, Any]]:
    """The people side of the queue: each lead with its consent state and last contact.

    A lead is a person, not a chat: the caller decides what to do, the gate
    decides whether it may be sent. Read-only.
    """
    cfg, _ = _load(config, path)
    posts = cfg.get("posts") or []
    rows = []
    for target in cfg.get("targets") or []:
        if str(target.get("kind") or "") not in USER_KINDS:
            continue
        if project_id and target.get("project_id") != project_id:
            continue
        sent = [post for post in posts
                if str(post.get("target_id") or "") == str(target.get("id") or "")]
        last = max(sent, key=lambda post: str(post.get("posted_at") or ""), default=None)
        row = dict(target)
        row["posts"] = len(sent)
        row["last_post_at"] = (last or {}).get("posted_at")
        row["last_post_ok"] = bool((last or {}).get("ok"))
        rows.append(row)
    rows.sort(key=lambda row: (row.get("consent") != "opted_in", str(row.get("display") or "").lower()))
    return rows


def list_drafts(config: dict[str, Any] | None = None, *, project_id: str | None = None,
                state: str | None = None, path: str | Path | None = None
                ) -> list[dict[str, Any]]:
    cfg, _ = _load(config, path)
    rows = cfg.get("drafts") or []
    if project_id:
        rows = [row for row in rows if row.get("project_id") == project_id]
    if state:
        rows = [row for row in rows if row.get("state") == state]
    return rows


def list_posts(config: dict[str, Any] | None = None, *, project_id: str | None = None,
               status: str | None = None, path: str | Path | None = None
               ) -> list[dict[str, Any]]:
    cfg, _ = _load(config, path)
    rows = cfg.get("posts") or []
    if project_id:
        rows = [row for row in rows if row.get("project_id") == project_id]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    return rows


# ── variants and rendering ───────────────────────────────────────────────────


def select_variant(variants: list[str] | tuple[str, ...] | None, key: Any) -> str:
    """Stable variant choice: the same key always picks the same wording."""
    items = [str(item) for item in (variants or []) if str(item).strip()]
    if not items:
        return ""
    digest = hashlib.sha256(str(key).encode("utf-8")).digest()
    return items[int.from_bytes(digest[:8], "big") % len(items)]


def group_link(target: dict[str, Any] | None) -> str:
    """The public link of a target, when one can be derived offline."""
    row = target or {}
    raw = str(row.get("target") or "")
    kind = str(row.get("kind") or "")
    if kind == "website" or raw.startswith(("http://", "https://")):
        return raw
    if raw.startswith("@"):
        return "https://t.me/" + raw[1:]
    return ""


def _project_ref(project_id: str) -> dict[str, Any]:
    """The project record for ``{project}``/``{url}``, with an honest fallback."""
    try:
        from .store import get_store

        project = get_store().get_project(project_id)
    except Exception:  # noqa: BLE001 — no store yet: placeholders fall back to the id
        project = None
    return project or {"id": project_id, "name": project_id}


def render(body: str, project: dict[str, Any] | None, target: dict[str, Any] | None) -> str:
    """Replace ``{project}``, ``{url}`` and ``{group_link}``.

    A placeholder with no value is left literal rather than blanked: an operator
    sees ``{url}`` in the review message and fixes it, instead of posting an
    empty link.
    """
    project = project or {}
    target = target or {}

    def substitute(match: re.Match[str]) -> str:
        key = match.group(1)
        if key == "project":
            value = str(project.get("name") or project.get("slug") or project.get("id") or "")
        elif key == "url":
            value = str(project.get("url") or project.get("website")
                        or target.get("url") or "")
        else:
            value = group_link(target)
        return value or match.group(0)

    return _PLACEHOLDER_RE.sub(substitute, str(body or ""))


def _rendered(draft: dict[str, Any], target: dict[str, Any]) -> str:
    return render(draft.get("body") or "", _project_ref(str(draft.get("project_id") or "")),
                  target)


# ── quota and time arithmetic ────────────────────────────────────────────────


def _created_day(account: dict[str, Any]) -> str:
    return _day(account.get("created_at"))


def in_warmup(account: dict[str, Any], day: str | None = None) -> bool:
    """The first :data:`WARMUP_DAYS` calendar days of an account."""
    if not account.get("warmup", True):
        return False
    today = _day(day or _iso(_now()))
    start = _created_day(account)
    if not start or not today:
        return True
    try:
        elapsed = (datetime.fromisoformat(today) - datetime.fromisoformat(start)).days
    except ValueError:
        return True
    return 0 <= elapsed < WARMUP_DAYS


def effective_daily_limit(account: dict[str, Any], target: dict[str, Any] | None = None,
                          day: str | None = None) -> int:
    limit = int(account.get("daily_limit") or DEFAULT_DAILY_LIMIT)
    if target and target.get("daily_limit"):
        limit = min(limit, int(target["daily_limit"]))
    if in_warmup(account, day):
        limit = min(limit, WARMUP_DAILY_LIMIT)
    return max(1, limit)


def spacing_minutes(account: dict[str, Any], draft_id: str) -> int:
    """Randomised spacing in ``min..max``, seeded by the draft id (stable in tests)."""
    low = int(account.get("spacing_min_minutes") or 0)
    high = int(account.get("spacing_max_minutes") or low)
    if high < low:
        low, high = high, low
    if high == low:
        return low
    digest = hashlib.sha256(f"{draft_id}:spacing".encode()).digest()
    return low + int.from_bytes(digest[:8], "big") % (high - low + 1)


def _posts_on(posts: list[dict[str, Any]], day: str, *, account: str | None = None,
              target_id: str | None = None) -> list[dict[str, Any]]:
    rows = []
    for post in posts:
        if post.get("status") not in {"posted", "deleted"}:
            continue
        if _day(post.get("posted_at")) != day:
            continue
        if account is not None and post.get("account") != account:
            continue
        if target_id is not None and post.get("target_id") != target_id:
            continue
        rows.append(post)
    return rows


def _chat_key(value: str) -> str:
    """Usernames are case-insensitive; a URL path is not."""
    raw = str(value or "").strip()
    if raw.startswith("@") or _NUMERIC_RE.fullmatch(raw):
        return raw.lower()
    return raw


def _same_chat(post: dict[str, Any], target: dict[str, Any]) -> bool:
    """Two target rows can name one chat; spacing and duplicates follow the chat."""
    chat = _chat_key(str(post.get("chat") or ""))
    key = _chat_key(str(target.get("target") or ""))
    if chat and key and chat == key:
        return True
    return bool(post.get("target_id")) and post.get("target_id") == target.get("id")


def _last_post(posts: list[dict[str, Any]], target: dict[str, Any]) -> dict[str, Any] | None:
    live = [post for post in posts
            if _same_chat(post, target)
            and post.get("status") in {"posted", "deleted"}
            and _as_dt(post.get("posted_at")) is not None]
    if not live:
        return None
    return max(live, key=lambda post: _as_dt(post.get("posted_at")) or _now())


def quota_today(account: str | None = None, *, config: dict[str, Any] | None = None,
                path: str | Path | None = None, now: Any = None) -> dict[str, Any]:
    """Posts used today per account, with the warmup and target caps applied."""
    cfg, _ = _load(config, path)
    day = _day(now or _iso(_now()))
    rows: list[dict[str, Any]] = []
    for item in cfg.get("accounts") or []:
        if account and item.get("name") != account:
            continue
        limit = effective_daily_limit(item, None, day)
        used = len(_posts_on(cfg.get("posts") or [], day, account=item.get("name")))
        rows.append({
            "account": item.get("name"),
            "date": day,
            "limit": limit,
            "used": used,
            "remaining": max(0, limit - used),
            "warmup": in_warmup(item, day),
            "enabled": bool(item.get("enabled", True)),
        })
    if account and not rows:
        raise OutreachError(f"no account named '{account}'")
    return {
        "date": day,
        "accounts": rows,
        "limit": rows[0]["limit"] if len(rows) == 1 else sum(r["limit"] for r in rows),
        "used": rows[0]["used"] if len(rows) == 1 else sum(r["used"] for r in rows),
    }


# ── the safety gate ──────────────────────────────────────────────────────────

#: An evidence text an earlier version wrote for an invitation that was only *sent*.
INFERRED_INVITE_CONSENT = "the person accepted an invitation"


def _directory_refusal(target: dict[str, Any]) -> str:
    """Why the tester directory forbids this person, or "" when it does not."""
    from . import testers

    try:
        for needle in (target.get("username"), target.get("target")):
            found = testers.find_tester(str(needle)) if needle else None
            if found and testers.is_suppressed(found, project_id=str(target.get("project_id") or "")):
                return "this person opted out; they are not contacted again"
    except Exception as exc:  # noqa: BLE001 — an unreadable opt-out list blocks the send
        return f"the opt-out list could not be read ({type(exc).__name__}); nothing is sent"
    return ""


def _block(blockers: list[dict[str, str]], check: str, detail: str) -> None:
    blockers.append({"check": check, "detail": detail})


def gate(
    draft: dict[str, Any],
    target: dict[str, Any],
    account: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
    now: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Decide whether this draft may be posted. Fails closed, like ``gates.py``.

    Returns ``{"ok", "blockers", "warnings", "checks", ...}``. Never sends and
    never writes: :func:`post_approved` acts only on a passing report.
    """
    cfg, _ = _load(config, None)
    moment = _as_dt(now) or _now()
    day = _day(moment)
    blockers: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    checks: list[dict[str, Any]] = []

    def passed(check: str, detail: str = "") -> None:
        checks.append({"check": check, "ok": True, "detail": detail})

    kind = str(target.get("kind") or "")
    rendered = _rendered(draft, target)
    body_hash = content_hash(rendered)
    link = canonical_url(rendered)
    spacing = spacing_minutes(account, str(draft.get("id") or ""))
    account_used = len(_posts_on(cfg.get("posts") or [], day, account=account.get("name")))
    target_used = len(_posts_on(cfg.get("posts") or [], day, target_id=target.get("id")))
    if kind in USER_KINDS:
        # Two allowances, never one: what the account may send in a day, and what
        # one person may receive. The report carries whichever is closer to full.
        lead_limit = max(1, min(
            int(cfg.get("lead_daily_limit") or DEFAULT_LEAD_DAILY_LIMIT),
            int(target.get("daily_limit") or DEFAULT_DAILY_LIMIT)))
        used, limit = min(
            ((account_used, effective_daily_limit(account, None, day)),
             (target_used, lead_limit)),
            key=lambda pair: (pair[1] - pair[0], pair[1]))
    else:
        used, limit = max(account_used, target_used), effective_daily_limit(account, target, day)

    # 1. the target is enabled
    if not target.get("enabled", True):
        _block(blockers, "target_enabled", "the target is disabled; enable it before posting")
    else:
        passed("target_enabled", str(target.get("title") or target.get("target") or ""))

    # 2. the account is enabled
    if not account.get("enabled", True):
        _block(blockers, "account_enabled",
               f"account '{account.get('name')}' is disabled")
    else:
        passed("account_enabled", str(account.get("name") or ""))

    # 3. the destination is one we may address at all: a group, a channel, a
    #    recording website — or a person who has recorded an opt-in.
    raw_target = str(target.get("target") or "")
    if kind in TELEGRAM_KINDS:
        if not raw_target:
            _block(blockers, "destination", "the target has no chat id or username")
        elif re.fullmatch(r"\d+", raw_target):
            _block(blockers, "destination",
                   "a positive numeric id is a user/private chat; groups and channels "
                   "have a negative id")
        elif raw_target.startswith("@") and raw_target[1:].lower().endswith("bot"):
            _block(blockers, "destination",
                   "that target is a bot; only groups and channels receive outreach")
        else:
            passed("destination", raw_target)
    elif kind == "website":
        passed("destination", "manual website transport")
        warnings.append({
            "check": "destination",
            "detail": "a website has no send API: post it yourself, then record the URL",
        })
    elif kind in USER_KINDS:
        if not raw_target:
            _block(blockers, "destination", "the lead target has no chat id or username")
        elif raw_target.startswith("@") and raw_target[1:].lower().endswith("bot"):
            _block(blockers, "destination",
                   "that target is a bot; a lead is a person, not a bot account")
        elif _positive_id(raw_target) and not str(target.get("username") or ""):
            _block(blockers, "lead_identity",
                   "a numeric lead id is not enough: it resolves to whoever holds that "
                   "id today. Re-add the lead with its @username so the person is "
                   "identified, not just numbered")
        else:
            passed("destination", raw_target)
    else:
        _block(blockers, "destination",
               f"'{kind}' is not a supported destination; use a group, a channel or a website")

    # 3b. a person may only be addressed by a testing campaign — the kind is a rule,
    # not a label, and a general campaign messaging a private chat is a spam generator.
    if kind in USER_KINDS:
        if str(target.get("campaign_kind") or "") != "testing":
            _block(blockers, "campaign_kind",
                   "a person can only be messaged by a testing campaign; re-add the lead "
                   "with campaign_kind='testing' from a testing-kind campaign")

    # 3c. a person needs recorded consent — the queue never infers it
    if kind in USER_KINDS:
        consent = str(target.get("consent") or "unknown")
        source = str(target.get("consent_source") or "")
        if consent == "opted_in" and source == INFERRED_INVITE_CONSENT:
            _block(blockers, "lead_consent",
                   "that opt-in was inferred from a sent invitation, which is not "
                   "consent; record the person's own answer")
        elif consent == "opted_in" and source:
            passed("lead_consent", f"opted in — {source}")
        elif consent == "opted_in":
            _block(blockers, "lead_consent",
                   "the opt-in has no recorded evidence; re-add the lead with "
                   "--consent-source naming the chat and message that granted it")
        elif consent == "declined":
            _block(blockers, "lead_consent",
                   "this person declined; a message would be unsolicited")
        else:
            _block(blockers, "lead_consent",
                   "no recorded opt-in for this person; record one with "
                   "`navig distribution telegram target-add --consent opted_in "
                   "--consent-source '<chat, message>'` before anything is sent")

    # 3d. an opt-out in the tester directory beats the consent cached on the target
    if kind in USER_KINDS:
        refusal = _directory_refusal(target)
        if refusal:
            _block(blockers, "suppressed", refusal)
        else:
            passed("suppressed", "no opt-out on record")

    # 4. the owner approved this exact draft
    state = str(draft.get("state") or "draft")
    if state != "approved":
        _block(blockers, "approval",
               f"the draft is '{state}'; approve it in NAVIG before posting")
    elif draft.get("approved_hash") and draft["approved_hash"] != body_hash:
        _block(blockers, "approval", "the body changed after approval; re-approve it")
    else:
        passed("approval", "approved")

    # 5. the day's quota, including the warmup cap
    warmup = in_warmup(account, day)
    if used >= limit:
        suffix = " (warmup cap)" if warmup else ""
        _block(blockers, "daily_limit",
               f"{used} post(s) already made today for this account/target; "
               f"limit is {limit}{suffix}")
    elif limit - used <= 1:
        warnings.append({"check": "daily_limit",
                         "detail": f"{used}/{limit} posts used today"})
        passed("daily_limit", f"{used}/{limit}")
    else:
        passed("daily_limit", f"{used}/{limit}")

    # 6. spacing to the same chat (randomised, deterministic per draft)
    last = _last_post(cfg.get("posts") or [], target)
    if kind in MESSAGING_KINDS and last is not None:
        posted_at = _as_dt(last.get("posted_at"))
        elapsed = (moment - posted_at).total_seconds() / 60 if posted_at else spacing
        if elapsed < spacing:
            wait = max(1, int(round(spacing - elapsed)))
            _block(blockers, "spacing",
                   f"the last post to this chat was {int(elapsed)} min ago; "
                   f"wait {wait} more min (spacing {spacing} min)")
        else:
            passed("spacing", f"{int(elapsed)} min since the last post")
    elif kind in MESSAGING_KINDS:
        passed("spacing", "no previous post to this chat")

    # 7. duplicate content or link inside the target's cooldown
    cooldown = int(target.get("cooldown_days") or 0)
    cutoff = moment - timedelta(days=cooldown)
    duplicates = [
        post for post in cfg.get("posts") or []
        if _same_chat(post, target)
        and post.get("status") in {"posted", "deleted"}
        and (_as_dt(post.get("posted_at")) or datetime.min.replace(tzinfo=timezone.utc)) >= cutoff
        and (post.get("content_hash") == body_hash
             or (bool(link) and post.get("canonical_url") == link))
    ]
    if duplicates:
        first = duplicates[0]
        same_link = bool(link) and first.get("canonical_url") == link
        what = "this link" if same_link else "this text"
        _block(blockers, "duplicate",
               f"{what} was already posted to this chat on {_day(first.get('posted_at'))} "
               f"(cooldown {cooldown} days)")
    else:
        passed("duplicate", "no duplicate inside the cooldown")

    # 8. another account in the same chat within the hour
    recent = [
        post for post in cfg.get("posts") or []
        if _same_chat(post, target)
        and post.get("status") in {"posted", "deleted"}
        and post.get("account") != account.get("name")
        and _as_dt(post.get("posted_at")) is not None
        and moment - (_as_dt(post.get("posted_at")) or moment) < CROSS_ACCOUNT_WINDOW
    ]
    if recent:
        other = recent[0]
        minutes = int((moment - (_as_dt(other.get("posted_at")) or moment)).total_seconds() / 60)
        _block(blockers, "duplicate_recent",
               f"account '{other.get('account')}' posted to this chat {minutes} min ago; "
               "wait until the hour is clear")
    else:
        passed("duplicate_recent", "no other account in this chat in the last hour")

    # 9. a dry run is honest about what it is
    if kind in MESSAGING_KINDS and len(rendered) > MAX_MESSAGE_CHARS:
        warnings.append({"check": "length",
                         "detail": f"the message is {len(rendered)} characters; "
                                   f"Telegram caps it at {MAX_MESSAGE_CHARS}"})
    if dry_run:
        warnings.append({"check": "dry_run",
                         "detail": "dry run: nothing is sent and nothing is recorded"})
    else:
        passed("dry_run", "live run")

    return {
        "ok": not blockers,
        "blockers": blockers,
        "warnings": warnings,
        "checks": checks,
        "rendered": rendered,
        "content_hash": body_hash,
        "canonical_url": link,
        "spacing_minutes": spacing,
        "daily_limit": limit,
        "used_today": used,
        "day": day,
    }


# ── the draft queue ──────────────────────────────────────────────────────────


def create_draft(
    project_id: str,
    target_id: str,
    body: str,
    *,
    variant_key: str = "",
    draft_id: str | None = None,
    config: dict[str, Any] | None = None,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """Queue one message for one target. Nothing is sent."""
    cfg, resolved = _load(config, path)
    target = _require_target(cfg, target_id)
    text = str(body or "").strip()
    if not text:
        raise OutreachError("a draft needs a body")
    now = _iso(_now())
    draft = _normalise_draft({
        "id": draft_id or f"draft-{uuid.uuid4().hex[:10]}",
        "project_id": str(project_id or target.get("project_id") or ""),
        "target_id": target["id"],
        "body": text,
        "variant_key": str(variant_key or ""),
        "state": "draft",
        "content_hash": content_hash(text),
        "created_at": now,
        "updated_at": now,
    })
    if find_draft(cfg, draft["id"]) is not None:
        raise OutreachError(f"draft '{draft['id']}' already exists")
    cfg["drafts"].append(draft)
    _save(cfg, resolved)
    return dict(draft)


def _review_header(draft: dict[str, Any], target: dict[str, Any],
                   account: dict[str, Any]) -> str:
    title = target.get("title") or target.get("target") or target.get("id")
    return (
        f"Outreach draft · {title}\n"
        "Awaiting approval — nothing is posted until you approve it\n"
        f"{draft.get('id')} · {target.get('kind')} · {target.get('language')} · "
        f"account {account.get('name')}\n"
        f"Approve in NAVIG: navig distribution telegram approve {draft.get('id')}"
    )


def send_for_review(
    draft_id: str,
    *,
    account: str | None = None,
    chat: str | None = None,
    client: Any = None,
    dry_run: bool = False,
    config: dict[str, Any] | None = None,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """Send the draft (header + words) to the owner's Saved Messages or review chat."""
    cfg, resolved = _load(config, path)
    draft = _require_draft(cfg, draft_id)
    if str(draft.get("state")) in {"approved", "posted"}:
        raise OutreachError(
            f"draft '{draft['id']}' is already {draft['state']}; it cannot go back for review"
        )
    target = _require_target(cfg, draft["target_id"])
    account_row = _pick_account(cfg, account)
    review_chat = str(chat or cfg.get("review_chat") or "me")
    entity = _chat_ref(review_chat)
    text = f"{_review_header(draft, target, account_row)}\n\n{_rendered(draft, target)}"
    if dry_run:
        return {"ok": True, "dry_run": True, "chat": review_chat, "text": text,
                "draft": dict(draft)}
    if client is not None:
        reference = _message_ref(_call(client, "send_message", entity, text), review_chat)
    else:
        reference = _send_message(account_row, entity, text)
    draft.update(state="sent_for_review", review_chat=review_chat,
                 review_message_id=reference.get("message_id"),
                 updated_at=_iso(_now()))
    _save(cfg, resolved)
    return {
        "ok": True,
        "dry_run": False,
        "chat": review_chat,
        "message_id": reference.get("message_id"),
        "text": text,
        "draft": dict(draft),
    }


def text_version(draft: dict[str, Any], config: dict[str, Any]) -> str:
    """The fingerprint of the words *draft* would post now; empty without its target.

    The same :func:`~.vacation_send.text_tag` the review card puts on Approve, so a
    screen can say which words its own Approve was pressed on.
    """
    from .vacation_send import text_tag  # vacation_send imports this module

    target = find_target(config, str(draft.get("target_id") or ""))
    return text_tag(_rendered(draft, target)) if target else ""


def approve(
    draft_id: str,
    *,
    note: str = "",
    by: str = "operator",
    config: dict[str, Any] | None = None,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """Record the owner's yes, bound to the rendered words."""
    cfg, resolved = _load(config, path)
    draft = _require_draft(cfg, draft_id)
    if draft.get("state") == "posted":
        raise OutreachError(f"draft '{draft['id']}' is already posted")
    target = _require_target(cfg, draft["target_id"])
    draft.update(
        state="approved",
        reviewer_note=str(note or "") or None,
        approved_by=by,
        approved_at=_iso(_now()),
        approved_hash=content_hash(_rendered(draft, target)),
        updated_at=_iso(_now()),
    )
    _save(cfg, resolved)
    return dict(draft)


def reject(
    draft_id: str,
    *,
    note: str = "",
    config: dict[str, Any] | None = None,
    path: str | Path | None = None,
) -> dict[str, Any]:
    cfg, resolved = _load(config, path)
    draft = _require_draft(cfg, draft_id)
    if draft.get("state") == "posted":
        raise OutreachError(f"draft '{draft['id']}' is already posted")
    draft.update(state="rejected", reviewer_note=str(note or "") or None,
                 rejected_at=_iso(_now()), updated_at=_iso(_now()))
    _save(cfg, resolved)
    return dict(draft)


# ── transport (lazy Telethon) ────────────────────────────────────────────────


def _import_telethon() -> Any:
    try:
        import telethon

        return telethon
    except Exception as exc:  # noqa: BLE001 — absence is a state, not a crash
        raise TelegramUnavailable(
            "telethon is not installed; the installer adds it, or `pip install telethon`"
        ) from exc


def resolve_credentials(account: dict[str, Any] | None = None) -> dict[str, Any]:
    """Credentials without touching the network: account → vault → env."""
    account = account or {}
    api_id = account.get("api_id")
    api_hash = account.get("api_hash")
    if api_id and api_hash:
        try:
            return {"api_id": int(api_id), "api_hash": str(api_hash), "source": "account"}
        except (TypeError, ValueError):
            logger.debug("outreach: account api_id is not an integer; using the vault/env")
    try:
        from navig.telegram import config as tg_config

        api_id = tg_config.get_api_id()
        api_hash = tg_config.get_api_hash()
        if api_id and api_hash:
            return {"api_id": int(api_id), "api_hash": str(api_hash), "source": "vault"}
    except Exception:  # noqa: BLE001 — no vault engine: the env is the fallback
        logger.debug("outreach: vault credentials unavailable", exc_info=True)
    env_id = os.environ.get("NAVIG_TG_API_ID")
    env_hash = os.environ.get("NAVIG_TG_API_HASH")
    if env_id and env_hash:
        try:
            return {"api_id": int(env_id), "api_hash": env_hash, "source": "env"}
        except ValueError:  # a non-numeric env id is not a credential
            pass
    return {"api_id": None, "api_hash": None, "source": None}


def _build_client(account: dict[str, Any]) -> Any:
    """A Telethon client: the vault session by default, or a file session."""
    telethon = _import_telethon()
    credentials = resolve_credentials(account)
    if account.get("session_path"):
        if credentials["api_id"] is None or not credentials["api_hash"]:
            raise TelegramUnavailable(
                "no api_id/api_hash for this account: set them on the account, in the "
                "vault (`navig telegram setup`), or in NAVIG_TG_API_ID / NAVIG_TG_API_HASH"
            )
        return telethon.TelegramClient(
            str(account["session_path"]), credentials["api_id"], credentials["api_hash"]
        )
    # The owner's existing vault-backed session — never a second account store.
    try:
        from navig.telegram.user_client import build_client as build_vault_client
    except Exception as exc:  # noqa: BLE001 — absence is a state, not a crash
        raise TelegramUnavailable(
            f"navig.telegram is not importable ({exc}); set account.session_path instead"
        ) from exc
    try:
        return build_vault_client()
    except Exception as exc:  # noqa: BLE001 — core raises its own typed errors
        raise TelegramUnavailable(str(exc)) from exc


async def _open_async(account: dict[str, Any]) -> Any:
    client = _build_client(account)
    try:
        await client.connect()
        authorized = await client.is_user_authorized()
    except Exception:  # noqa: BLE001 — close, then re-raise the real failure
        await _close_async(client)
        raise
    if not authorized:
        await _close_async(client)
        raise TelegramNotLoggedIn(
            "the Telegram user session is not logged in; run `navig telegram login <phone>`"
        )
    return client


async def _close_async(client: Any) -> None:
    try:
        await client.disconnect()
    except Exception:  # noqa: BLE001 — a failed close must not mask the result
        logger.debug("outreach: disconnect failed", exc_info=True)


def _message_ref(message: Any, chat: str | int) -> dict[str, Any]:
    """Normalise a Telethon Message (or a fake's dict) for the journal."""
    if message is None:
        return {"message_id": None, "chat_id": _chat_ref(chat), "url": None}
    if isinstance(message, dict):
        message_id = message.get("id") or message.get("message_id")
        chat_id = message.get("chat_id") or _chat_ref(chat)
        username = message.get("username")
    else:
        message_id = getattr(message, "id", None)
        chat_object = getattr(message, "chat", None)
        chat_id = getattr(message, "chat_id", None) or getattr(chat_object, "id", None)
        username = getattr(chat_object, "username", None)
        chat_id = chat_id or _chat_ref(chat)
    link = f"https://t.me/{username}/{message_id}" if username and message_id else None
    return {"message_id": message_id, "chat_id": chat_id, "url": link}


_MENTION_BY_ID_RE = re.compile(r"tg://user\?id=\d+")
#: Telegram refuses a scheduled message further out than this.
MAX_SCHEDULE_AHEAD = timedelta(days=365)
#: A "scheduled" time this close to now is a send, not a schedule.
MIN_SCHEDULE_AHEAD = timedelta(minutes=2)


def _validate_schedule(schedule: Any, now: datetime) -> datetime:
    """A timezone-aware future time Telegram will accept. A naive time is local time."""
    try:
        when = schedule if isinstance(schedule, datetime) else datetime.fromisoformat(str(schedule))
    except ValueError as exc:
        raise OutreachError(f"not a date and time: {schedule!r} (use 2026-12-01T12:00)") from exc
    if when.tzinfo is None:
        when = when.astimezone()
    if when - now < MIN_SCHEDULE_AHEAD:
        raise OutreachError(f"the scheduled time {when.isoformat()} is not in the future "
                            f"(at least {int(MIN_SCHEDULE_AHEAD.total_seconds() // 60)} min ahead)")
    if when - now > MAX_SCHEDULE_AHEAD:
        raise OutreachError("Telegram schedules at most 365 days ahead")
    return when


def _chat_ref(chat: Any) -> Any:
    if isinstance(chat, str) and _NUMERIC_RE.fullmatch(chat.strip()):
        return int(chat)
    return chat


def _send_message(account: dict[str, Any], chat: Any, text: str, *,
                  schedule: datetime | None = None) -> dict[str, Any]:
    try:
        return _run_sync(_send_message_async(account, chat, text, schedule=schedule))
    except TelegramError:
        raise
    except Exception as exc:  # noqa: BLE001 — a transport failure is a receipt
        raise TelegramError(_safe_error(exc)) from exc


async def _send_message_async(account: dict[str, Any], chat: Any,
                              text: str, *, schedule: datetime | None = None) -> dict[str, Any]:
    client = await _open_async(account)
    try:
        if _MENTION_BY_ID_RE.search(text):
            # A `[name](tg://user?id=N)` mention only notifies when the session
            # knows that user; reading the chat's members teaches it every one.
            await client.get_participants(chat)
        if schedule is not None:
            message = await client.send_message(chat, text, schedule=schedule)
        else:
            message = await client.send_message(chat, text)
        return _message_ref(message, chat)
    finally:
        await _close_async(client)


def _fetch_messages(account: dict[str, Any],
                    chats: dict[Any, list[int]]) -> dict[Any, list[Any]]:
    try:
        return _run_sync(_fetch_messages_async(account, chats))
    except TelegramError:
        raise
    except Exception as exc:  # noqa: BLE001 — a failed check is a reportable error
        raise TelegramError(_safe_error(exc)) from exc


async def _fetch_messages_async(account: dict[str, Any],
                                chats: dict[Any, list[int]]) -> dict[Any, list[Any]]:
    client = await _open_async(account)
    try:
        return {chat: list(await client.get_messages(chat, ids=ids))
                for chat, ids in chats.items()}
    finally:
        await _close_async(client)


# ── posting and verification ─────────────────────────────────────────────────


def _new_post(draft: dict[str, Any], target: dict[str, Any], account: str, *,
              chat_id: Any, message_id: Any, message_url: str | None,
              link: str, body_hash: str, moment: datetime,
              status: str, error: str | None = None) -> dict[str, Any]:
    return {
        "id": f"post-{uuid.uuid4().hex[:10]}",
        "draft_id": draft["id"],
        "target_id": target["id"],
        "chat": target.get("target"),
        "project_id": draft.get("project_id"),
        "account": account,
        "chat_id": chat_id,
        "message_id": message_id,
        "message_url": message_url,
        "canonical_url": link or (message_url or ""),
        "content_hash": body_hash,
        "posted_at": _iso(moment),
        "status": status,
        "error": error,
    }


def post_approved(
    draft_id: str,
    *,
    account: str | None = None,
    client: Any = None,
    dry_run: bool = False,
    url: str = "",
    config: dict[str, Any] | None = None,
    path: str | Path | None = None,
    now: Any = None,
    schedule: Any = None,
) -> dict[str, Any]:
    """Gate → send → journal. The only function that reaches a transport.

    ``dry_run`` runs the full gate and returns what would happen without sending
    or writing. A website target returns a manual package; pass ``url`` (or call
    :func:`record_manual_post`) once the operator has submitted it.

    ``schedule`` hands the message to Telegram's own scheduler: it waits in the
    chat's Scheduled list and goes out from the account at that time. The gate is
    judged AT that time (that day's quota, spacing, duplicates) and the journal row
    is dated then, so later posts are judged against it. Telegram gives the message
    a new id when it goes out, so a scheduled row keeps no message id.
    """
    if schedule is not None:
        schedule = _validate_schedule(schedule, _as_dt(now) or _now())
    cfg, resolved = _load(config, path)
    draft = _require_draft(cfg, draft_id)
    target = _require_target(cfg, draft["target_id"])
    try:
        account_row = _account_for_gate(cfg, account, target)
    except OutreachError as exc:
        return {"ok": False, "error": str(exc), "draft": dict(draft), "gate": None}

    moment = schedule or _as_dt(now) or _now()
    if schedule is not None and target.get("kind") not in MESSAGING_KINDS:
        return {"ok": False, "error": "only a Telegram chat can be scheduled",
                "draft": dict(draft), "gate": None}
    report = gate(draft, target, account_row, config=cfg, now=moment, dry_run=dry_run)
    if not report["ok"]:
        draft["updated_at"] = _iso(_as_dt(now) or _now())
        _save(cfg, resolved)
        detail = "; ".join(item["detail"] for item in report["blockers"])
        return {"ok": False, "blocked": True, "error": detail, "draft": dict(draft),
                "gate": report}

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "would_send": {
                "account": account_row.get("name"),
                "target": target.get("target"),
                "chat_id": _chat_ref(target.get("target")),
                "text": report["rendered"],
                "spacing_minutes": report["spacing_minutes"],
                "daily_limit": report["daily_limit"],
                "scheduled_for": _iso(schedule) if schedule else None,
            },
            "draft": dict(draft),
            "gate": report,
        }

    if target.get("kind") == "website":
        package = {
            "kind": "website",
            "target": target.get("target"),
            "title": target.get("title") or target.get("target"),
            "language": target.get("language"),
            "body": report["rendered"],
            "instructions": (
                "Submit this text on the site yourself, then record the public URL with "
                f"`navig distribution telegram post {draft['id']} --url <public-url>`."
            ),
        }
        if url:
            return record_manual_post(draft["id"], url, target=target, draft=draft,
                                      report=report, config=cfg, path=resolved, now=moment)
        return {
            "ok": True,
            "manual": True,
            "draft": dict(draft),
            "gate": report,
            "package": package,
            "record_with": f"navig distribution telegram post {draft['id']} --url <public-url>",
        }

    try:
        entity = _chat_ref(str(target["target"]))
        extra = {"schedule": schedule} if schedule is not None else {}
        if client is not None:
            reference = _message_ref(
                _call(client, "send_message", entity, report["rendered"], **extra),
                str(target["target"]),
            )
        else:
            reference = _send_message(account_row, entity, report["rendered"], **extra)
    except Exception as exc:  # noqa: BLE001 — a transport failure is a journal row
        error = _safe_error(exc)
        post = _new_post(draft, target, str(account_row.get("name")), chat_id=None,
                         message_id=None, message_url=None, link=report["canonical_url"],
                         body_hash=report["content_hash"], moment=moment,
                         status="error", error=error)
        cfg["posts"].append(post)
        draft.update(state="failed", updated_at=_iso(moment))
        target["last_error"] = error
        _save(cfg, resolved)
        return {"ok": False, "error": error, "draft": dict(draft), "gate": report,
                "post": post}

    scheduled = schedule is not None
    post = _new_post(
        draft,
        target,
        str(account_row.get("name")),
        chat_id=reference.get("chat_id") or target["target"],
        message_id=None if scheduled else reference.get("message_id"),
        message_url=None if scheduled else reference.get("url"),
        link=report["canonical_url"],
        body_hash=report["content_hash"],
        moment=moment,
        status="posted",
    )
    if scheduled:
        post["scheduled"] = True
        post["scheduled_message_id"] = reference.get("message_id")
    cfg["posts"].append(post)
    draft.update(state="posted", content_hash=report["content_hash"],
                 posted_at=_iso(moment), updated_at=_iso(_as_dt(now) or _now()),
                 message_id=post["message_id"],
                 message_url=post["message_url"],
                 scheduled=scheduled)
    target["last_error"] = None
    _save(cfg, resolved)
    return {"ok": True, "published": not scheduled, "scheduled": scheduled,
            "draft": dict(draft), "post": dict(post), "gate": report}


def record_manual_post(
    draft_id: str,
    url: str,
    *,
    note: str = "",
    target: dict[str, Any] | None = None,
    draft: dict[str, Any] | None = None,
    report: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    path: str | Path | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Journal an operator's own submission to a non-Telegram destination."""
    cfg, resolved = _load(config, path)
    draft = draft or _require_draft(cfg, draft_id)
    target = target or _require_target(cfg, draft["target_id"])
    if draft.get("state") == "posted":
        raise OutreachError(f"draft '{draft['id']}' is already posted")
    moment = _as_dt(now) or _now()
    report = report or gate(draft, target, _account_for_gate(cfg, None, target),
                            config=cfg, now=moment)
    if report.get("blockers"):
        detail = "; ".join(item["detail"] for item in report["blockers"])
        raise OutreachError(f"the target did not pass the gate: {detail}")
    link = ""
    if url:
        try:
            link = urls.canonical_key(url)
        except urls.UrlError as exc:
            raise OutreachError(f"'{url}' is not an absolute public URL") from exc
    post = _new_post(draft, target, "manual", chat_id=None, message_id=None,
                     message_url=url or None, link=link or report.get("canonical_url") or "",
                     body_hash=report.get("content_hash") or content_hash(draft.get("body") or ""),
                     moment=moment, status="posted")
    post["note"] = str(note or "")
    cfg["posts"].append(post)
    draft.update(state="posted", posted_at=_iso(moment), updated_at=_iso(moment),
                 content_hash=post["content_hash"], posted_url=url or None)
    _save(cfg, resolved)
    return {"ok": True, "published": True, "manual": True, "draft": dict(draft),
            "post": post, "gate": report}


def verify_posts(
    *,
    draft_id: str | None = None,
    account: str | None = None,
    client: Any = None,
    config: dict[str, Any] | None = None,
    path: str | Path | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Ask Telegram whether each journalled message is still there."""
    cfg, resolved = _load(config, path)
    moment = _as_dt(now) or _now()
    candidates = [
        post for post in cfg.get("posts") or []
        if post.get("status") == "posted" and post.get("message_id")
        and (draft_id is None or post.get("draft_id") == draft_id)
    ]
    if not candidates:
        return {"ok": True, "checked": 0, "deleted": 0, "errors": [], "posts": []}

    grouped: dict[str, list[dict[str, Any]]] = {}
    for post in candidates:
        name = str(post.get("account") or "") if account is None else account
        grouped.setdefault(name, []).append(post)

    deleted = 0
    touched = False
    errors: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    for name, posts in grouped.items():
        account_row = find_account(cfg, name) or _pick_account(cfg, account)
        by_chat: dict[str, list[dict[str, Any]]] = {}
        for post in posts:
            by_chat.setdefault(str(post.get("chat_id") or ""), []).append(post)
        requests = {_chat_ref(chat): [int(post["message_id"]) for post in rows]
                    for chat, rows in by_chat.items()}
        try:
            if client is not None:
                fetched = {chat: _call(client, "get_messages", chat, ids)
                           for chat, ids in requests.items()}
            else:
                fetched = _fetch_messages(account_row, requests)
        except Exception as exc:  # noqa: BLE001 — a failed check is reported, not raised
            errors.append({"account": name, "error": _safe_error(exc)})
            continue
        for chat, rows in by_chat.items():
            messages = list(fetched.get(_chat_ref(chat)) or [])
            for index, post in enumerate(rows):
                message = messages[index] if index < len(messages) else None
                touched = True
                if message is None:
                    post["status"] = "deleted"
                    post["verified_at"] = _iso(moment)
                    deleted += 1
                    changed.append(dict(post))
                else:
                    post["verified_at"] = _iso(moment)
    if touched:
        _save(cfg, resolved)
    return {"ok": not errors, "checked": len(candidates), "deleted": deleted,
            "errors": errors, "posts": changed}


# ── status ───────────────────────────────────────────────────────────────────


def status(*, config: dict[str, Any] | None = None, path: str | Path | None = None,
           now: Any = None) -> dict[str, Any]:
    """One honest summary: registries, queue states, today's quota, last errors."""
    cfg, resolved = _load(config, path)
    moment = _as_dt(now) or _now()
    day = _day(moment)
    drafts = cfg.get("drafts") or []
    targets = cfg.get("targets") or []
    accounts = cfg.get("accounts") or []
    posts = cfg.get("posts") or []
    by_state: dict[str, int] = {}
    for draft in drafts:
        state = str(draft.get("state") or "draft")
        by_state[state] = by_state.get(state, 0) + 1
    by_kind: dict[str, int] = {}
    for target in targets:
        kind = str(target.get("kind") or "")
        by_kind[kind] = by_kind.get(kind, 0) + 1
    quota_rows = []
    for account_row in accounts:
        limit = effective_daily_limit(account_row, None, day)
        used = len(_posts_on(posts, day, account=account_row.get("name")))
        quota_rows.append({
            "account": account_row.get("name"),
            "enabled": bool(account_row.get("enabled", True)),
            "warmup": in_warmup(account_row, day),
            "limit": limit,
            "used": used,
            "remaining": max(0, limit - used),
        })
    pending = [draft["id"] for draft in drafts if draft.get("state") == "sent_for_review"]
    approved = [draft["id"] for draft in drafts if draft.get("state") == "approved"]
    if approved:
        next_step = f"post the approved draft: {approved[0]}"
    elif pending:
        next_step = f"decide the reviewed draft: {pending[0]}"
    elif by_state.get("draft"):
        next_step = f"send {by_state['draft']} queued draft(s) for review: `telegram review`"
    else:
        next_step = "create a draft with `telegram draft`"
    return {
        "config_path": str(resolved),
        "review_chat": cfg.get("review_chat") or "me",
        "dry_run": bool(cfg.get("dry_run")),
        "accounts": len(accounts),
        "enabled_accounts": len([a for a in accounts if a.get("enabled", True)]),
        "targets": len(targets),
        "enabled_targets": len([t for t in targets if t.get("enabled", True)]),
        "targets_by_kind": by_kind,
        "drafts": len(drafts),
        "drafts_by_state": by_state,
        "posts": len(posts),
        "posts_today": len(_posts_on(posts, day)),
        "deleted_posts": len([p for p in posts if p.get("status") == "deleted"]),
        "quota": quota_rows,
        "pending_review": pending,
        "approved": approved,
        "target_errors": [
            {"target": target.get("id"), "error": target.get("last_error")}
            for target in targets if target.get("last_error")
        ],
        "next_step": next_step,
        "now": _iso(moment),
    }
