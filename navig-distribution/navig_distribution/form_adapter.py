"""Reviewed form adapters — a map per destination, never a generic filler.

The rule this module enforces: an adapter exists only for a destination whose
live form somebody actually read, and the map records *when* and *what* was
read. Without a map the app refuses and hands over a manual package.

A map is a small JSON file under ``data/adapters/<channel-id>.json``::

    {
      "channel_id": "newrpg",
      "url": "https://newrpg.com/add-game",
      "reviewed_at": "2026-10-19",
      "reviewed_by": "operator",
      "review_notes": "six-step form; step 1 is the basic info page",
      "fields": [
        {"slot": "title", "selector": "input[name=title]"},
        {"slot": "longDescription", "selector": "textarea[name=description]"},
        {"slot": "url", "selector": "input[name=url]"},
        {"slot": "screenshots", "selector": "input[type=file]"}
      ],
      "submit_selector": "button[type=submit]",
      "completion": {"kind": "url_changes", "note": "redirects to /games/<slug>"}
    }

The engine fills slots by selector (not by guessing labels), uploads media
through ``navig_browser.cdp_actions.upload``, requires a preview before the
submit click, and re-reads the URL afterwards. It never solves a challenge:
a CAPTCHA or an anti-bot interstitial is a stop, recorded as such.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Protocol

from . import adapters, policy
from .content import redact

ADAPTER_DIR = Path(__file__).parent / "data" / "adapters"

SLOTS = {"title", "shortDescription", "longDescription", "url", "category", "tags",
         "email", "screenshots", "submit"}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class FormOperator(Protocol):
    """The page operations a run needs. Injected, so a run is testable without a browser."""

    async def navigate(self, url: str) -> None: ...
    async def fill(self, selector: str, value: str) -> None: ...
    async def upload(self, selector: str, paths: list[str]) -> None: ...
    async def preview(self) -> str: ...
    async def submit(self, selector: str) -> None: ...
    async def current_url(self) -> str: ...
    async def page_text(self) -> str: ...


def map_path(channel_id: str) -> Path:
    return ADAPTER_DIR / f"{channel_id}.json"


def load_map(channel_id: str) -> dict[str, Any] | None:
    path = map_path(channel_id)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def validate_map(record: dict[str, Any] | None) -> list[str]:
    """Everything wrong with a map, in one pass. Empty list = usable."""
    errors: list[str] = []
    if not isinstance(record, dict):
        return ["map is not an object"]
    for key in ("channel_id", "url", "reviewed_at", "reviewed_by", "review_notes"):
        if not str(record.get(key) or "").strip():
            errors.append(f"{key} is required")
    if record.get("reviewed_at") and not _DATE_RE.match(str(record["reviewed_at"])):
        errors.append("reviewed_at must be an ISO date (YYYY-MM-DD)")
    fields = record.get("fields") or []
    if not isinstance(fields, list) or not fields:
        errors.append("fields must be a non-empty list")
        fields = []
    seen: set[str] = set()
    for index, field in enumerate(fields):
        if not isinstance(field, dict):
            errors.append(f"fields[{index}] is not an object")
            continue
        slot = str(field.get("slot") or "")
        if slot not in SLOTS:
            errors.append(f"fields[{index}].slot '{slot}' is not one of {sorted(SLOTS)}")
        if slot in seen:
            errors.append(f"fields[{index}].slot '{slot}' appears twice")
        seen.add(slot)
        if not str(field.get("selector") or "").strip():
            errors.append(f"fields[{index}].selector is required")
    if not str(record.get("submit_selector") or "").strip():
        errors.append("submit_selector is required")
    if not any(f.get("slot") == "title" for f in fields if isinstance(f, dict)):
        errors.append("the map must fill a title")
    return errors


def available(channel: dict[str, Any]) -> bool:
    """A destination is automatable only with a valid map AND the site's permission."""
    if str(channel.get("automation_policy")) != "allowed":
        return False
    record = load_map(str(channel.get("id") or ""))
    return bool(record) and not validate_map(record)


def build_values(*, content: dict[str, Any], body: str, destination: str,
                 channel: dict[str, Any]) -> dict[str, str]:
    """Map content onto the slots a form expects. No invention: empty stays empty."""
    meta = content.get("meta") or {}
    tags = meta.get("tags") or []
    return {
        "title": str(content.get("title") or ""),
        "shortDescription": " ".join(body.split())[:160],
        "longDescription": body,
        "url": str(meta.get("canonical_url") or destination),
        "category": str(channel.get("category") or ""),
        "tags": ", ".join(str(tag) for tag in tags),
        "email": "",
    }


async def run(
    *,
    channel: dict[str, Any],
    content: dict[str, Any],
    body: str,
    destination: str,
    identity: dict[str, Any],
    operator: FormOperator,
    assets: list[dict[str, Any]] | None = None,
    mode: str = policy.APPROVAL,
) -> dict[str, Any]:
    """Drive a reviewed form. Every failure is a result, never an exception."""
    record = load_map(str(channel.get("id") or ""))
    problems = validate_map(record) if record else ["no reviewed map for this destination"]
    if problems:
        return {"ok": False, "published": False, "error": "; ".join(problems),
                "stage": "map"}

    assert record is not None
    try:
        # Refuses MANUAL mode, unknown automation, ineligible status and drift.
        adapters.assert_cdp_safety(
            mode=mode, channel=channel, destination=destination,
            approved_destination=str(record.get("url") or destination), debug_port=None)
    except adapters.CdpSafetyError as exc:
        return {"ok": False, "published": False, "error": str(exc), "stage": "safety"}

    values = build_values(content=content, body=body, destination=destination, channel=channel)
    paths = [str(a.get("path")) for a in assets or [] if a.get("path")]

    try:
        await operator.navigate(str(record["url"]))
        for field in record["fields"]:
            slot = str(field["slot"])
            selector = str(field["selector"])
            if slot == "screenshots":
                if paths:
                    await operator.upload(selector, paths)
                continue
            if slot == "submit":
                continue
            value = values.get(slot, "")
            if value:
                await operator.fill(selector, value)

        preview = await operator.preview()
        if not preview.strip():
            return {"ok": False, "published": False, "error": "no preview was visible; refusing to submit blind",
                    "stage": "preview"}

        text = (await operator.page_text()).lower()
        for marker in ("captcha", "are you a robot", "verify you are human", "cloudflare"):
            if marker in text:
                return {"ok": False, "published": False, "stage": "challenge",
                        "error": f"the destination presented a challenge ('{marker}'); a human must finish this"}

        before = await operator.current_url()
        await operator.submit(str(record["submit_selector"]))
        after = await operator.current_url()
        return {
            "ok": True,
            "published": False,
            "stage": "submitted",
            "pending_review": True,
            "url": after if after != before else None,
            "note": f"submitted as {identity.get('label')}; confirm the public URL before recording it",
            "evidence": redact(f"form {record['channel_id']} · {after}"),
        }
    except Exception as exc:  # noqa: BLE001 — a transport failure is a result
        return {"ok": False, "published": False, "stage": "driver",
                "error": redact(str(exc))[:400],
                "hint": "do not retry automatically: check the page, then run again"}


def run_sync(**kwargs: Any) -> dict[str, Any]:
    """Run :func:`run` from synchronous code, whether or not a loop is running.

    The executor is deliberately NOT a ``with`` block: its exit joins the worker,
    which would defeat the timeout. The coroutine is bounded with
    ``asyncio.wait_for`` so a hung driver returns instead of wedging the caller.
    """
    import asyncio
    import concurrent.futures

    def bounded() -> dict[str, Any]:
        return asyncio.run(asyncio.wait_for(run(**kwargs), timeout=180))

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return bounded()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(bounded).result(timeout=200)
    finally:
        pool.shutdown(wait=False)


# Suggestions only: a draft names the slot a field *looks* like, a human decides.
_TYPE_HINTS = {"email": "email", "url": "url", "file": "screenshots", "textarea": "longDescription"}
_WORD_HINTS = (
    ("email", ("email", "e-mail")),
    ("url", ("url", "website", "homepage", "link", "site")),
    ("shortDescription", ("tagline", "short", "summary", "subtitle", "pitch")),
    ("longDescription", ("description", "about", "details", "body")),
    ("tags", ("tag", "keyword")),
    ("category", ("category", "genre")),
    ("screenshots", ("screenshot", "image", "logo", "media", "file")),
    ("title", ("title", "name", "game", "app", "project")),
)


def _suggest(field: dict[str, Any], taken: set[str]) -> str | None:
    by_type = _TYPE_HINTS.get(str(field.get("type") or ""))
    words = " ".join(str(field.get(k) or "") for k in ("name", "id", "label")).lower()
    candidates = [by_type] if by_type else []
    candidates += [slot for slot, hints in _WORD_HINTS if any(h in words for h in hints)]
    for slot in candidates:
        if slot and slot not in taken:
            return slot
    return None


def draft_map(*, channel: dict[str, Any], inspection: dict[str, Any], inspected_at: str) -> dict[str, Any]:
    """A review draft from a read-only inspection of the live form.

    It is deliberately NOT a usable map: no field carries a ``slot`` (only a
    ``suggested_slot``), and ``reviewed_at``/``reviewed_by``/``review_notes`` and
    ``submit_selector`` are empty, so :func:`validate_map` rejects it until a
    person has read the form, confirmed each slot and signed the review.
    """
    taken: set[str] = set()
    fields = []
    for observed in inspection.get("fields") or []:
        if not isinstance(observed, dict) or not observed.get("selector"):
            continue
        slot = _suggest(observed, taken)
        if slot:
            taken.add(slot)
        fields.append({
            "selector": str(observed["selector"]),
            "suggested_slot": slot,
            "observed": {k: observed.get(k) for k in ("tag", "type", "name", "label", "required", "multiple")},
        })
    submits = [s for s in inspection.get("submits") or [] if isinstance(s, dict) and s.get("selector")]
    return {
        "channel_id": str(channel.get("id") or ""),
        "url": str(inspection.get("url") or channel.get("url") or ""),
        "reviewed_at": "",
        "reviewed_by": "",
        "review_notes": "",
        "fields": fields,
        "submit_selector": "",
        "submit_candidates": submits,
        "completion": {"kind": "url_changes", "note": ""},
        "draft": {
            "inspected_at": inspected_at,
            "page_title": str(inspection.get("title") or ""),
            "forms_on_page": inspection.get("forms"),
            "challenge_seen": bool(inspection.get("challenge")),
            "automation_policy": str(channel.get("automation_policy") or "unknown"),
            "to_finish": [
                "read the live form and the site's rules on automated submission",
                "for each field you keep: rename suggested_slot to slot (or delete the field)",
                "set submit_selector from submit_candidates",
                "fill reviewed_at (YYYY-MM-DD), reviewed_by and review_notes",
                f"save as data/adapters/{channel.get('id')}.json, then: navig distribution adapters",
            ],
        },
    }


def maps() -> list[dict[str, Any]]:
    """Every map on disk with its validation state — the operator's review queue."""
    out: list[dict[str, Any]] = []
    if not ADAPTER_DIR.is_dir():
        return out
    for path in sorted(ADAPTER_DIR.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            out.append({"file": path.name, "ok": False, "errors": ["unparseable JSON"]})
            continue
        problems = validate_map(record)
        out.append({
            "file": path.name,
            "channel_id": (record or {}).get("channel_id"),
            "reviewed_at": (record or {}).get("reviewed_at"),
            "ok": not problems,
            "errors": problems,
        })
    return out
