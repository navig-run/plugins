"""The live :class:`form_adapter.FormOperator` — NAVIG's CDP engine, one named profile.

``form_adapter.run`` drives a *reviewed* map through an injected operator; until
this module the only operator was the test fake, so every form destination ended
in "open it in an authorized browser profile". This is that operator.

Rules it enforces on top of the map's own safety checks:

* **An explicit, named automation profile.** The operator never guesses a
  browser: the caller names a profile from ``navig cdp profile list``. A profile
  that points at the person's real Chrome data (``real=True``) is refused — the
  mission forbids attaching to a personal browsing session.
* **One run per destination at a time.** A cross-process lock file per channel
  (``<data>/distribution/locks``) stops the CLI and the OS app from submitting
  the same destination concurrently; a stale lock (dead run) expires.
* **Evidence, never secrets.** The preview is a screenshot written to the
  evidence folder plus the page title; cookies and storage are never read.

Every page operation goes through ``navig_browser.cdp_actions`` (the same API
the ``navig cdp`` verbs and MCP tools use), so isolation and the safe-mode
interlocks stay where they already live.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

LOCK_TTL_SECONDS = 15 * 60
SUBMIT_SETTLE_SECONDS = 10.0


class OperatorError(RuntimeError):
    """A page operation failed; ``form_adapter.run`` turns it into a result."""


def _cdp():
    from navig_browser import cdp_actions

    return cdp_actions


def _lock_dir() -> Path:
    from navig.platform import paths

    directory = paths.data_dir() / "distribution" / "locks"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@contextmanager
def destination_lock(channel_id: str, *, directory: Path | None = None,
                     ttl: float = LOCK_TTL_SECONDS) -> Iterator[Path]:
    """Hold an exclusive per-destination lock for the length of one submission.

    ``O_CREAT|O_EXCL`` is atomic on every platform we run on, so two processes
    cannot both win. A lock older than ``ttl`` belongs to a dead run and is
    replaced once (never more — a fresh holder always wins the race).
    """
    base = directory or _lock_dir()
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in channel_id) or "unknown"
    path = base / f"form-{safe}.lock"
    for attempt in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except FileNotFoundError:
                continue
            if attempt == 0 and age > ttl:
                path.unlink(missing_ok=True)
                continue
            raise OperatorError(
                f"another submission to '{channel_id}' is in progress; wait for it to finish")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"pid": os.getpid(), "at": time.time()}))
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)
        return
    raise OperatorError(f"could not take the submission lock for '{channel_id}'")


def resolve_profile_port(profile: str) -> int:
    """Open (or reuse) a named AUTOMATION profile and return its CDP port."""
    from navig_browser import profiles

    record = profiles.get_profile(profile)
    if record is None:
        raise OperatorError(f"no browser profile named '{profile}' "
                            "(create one with: navig cdp profile new <name>)")
    if getattr(record, "real", False):
        raise OperatorError(f"'{profile}' is a personal browser profile; "
                            "distribution only submits from a dedicated automation profile")
    opened = _cdp().profile_open(profile, context="script")
    if not opened.get("ok"):
        raise OperatorError(str(opened.get("error") or f"could not open profile '{profile}'"))
    return int(opened["port"])


class CdpFormOperator:
    """``FormOperator`` over a CDP port that belongs to a named automation profile."""

    def __init__(self, port: int, *, evidence_dir: Path | None = None,
                 settle_seconds: float = SUBMIT_SETTLE_SECONDS) -> None:
        self.port = int(port)
        self.evidence_dir = evidence_dir
        self.settle_seconds = settle_seconds
        self.last_preview_path: str | None = None

    @classmethod
    def for_profile(cls, profile: str, **kwargs: Any) -> "CdpFormOperator":
        return cls(resolve_profile_port(profile), **kwargs)

    async def _eval(self, expression: str) -> Any:
        result = await _cdp().eval_js(self.port, expression)
        if not result.get("ok"):
            raise OperatorError(str(result.get("error") or "page script failed"))
        return result.get("result")

    async def navigate(self, url: str) -> None:
        result = await _cdp().navigate(self.port, url)
        if not result.get("ok"):
            raise OperatorError(str(result.get("error") or f"could not open {url}"))

    async def fill(self, selector: str, value: str) -> None:
        # Set the value the way a user would leave it: native setter (so React
        # and friends see it), then input + change events.
        script = (
            "(() => {"
            f" const el = document.querySelector({json.dumps(selector)});"
            " if (!el) return 'missing';"
            " const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype"
            "   : el.tagName === 'SELECT' ? HTMLSelectElement.prototype : HTMLInputElement.prototype;"
            " const setter = Object.getOwnPropertyDescriptor(proto, 'value');"
            f" if (setter && setter.set) setter.set.call(el, {json.dumps(value)});"
            f" else el.value = {json.dumps(value)};"
            " el.dispatchEvent(new Event('input', {bubbles: true}));"
            " el.dispatchEvent(new Event('change', {bubbles: true}));"
            " return 'ok';"
            "})()"
        )
        if await self._eval(script) != "ok":
            raise OperatorError(f"the reviewed field '{selector}' is not on the page; the map is stale")

    async def upload(self, selector: str, paths: list[str]) -> None:
        result = await _cdp().upload(self.port, selector=selector, paths=paths)
        if not result.get("ok"):
            raise OperatorError(str(result.get("error") or "upload failed"))

    async def preview(self) -> str:
        title = str(await self._eval("document.title") or "")
        out = None
        if self.evidence_dir is not None:
            self.evidence_dir.mkdir(parents=True, exist_ok=True)
            out = str(self.evidence_dir / f"form-preview-{int(time.time())}.png")
        shot = await _cdp().screenshot(self.port, out=out)
        if shot.get("ok") and shot.get("via") != "cdp":
            # screenshot() falls back to an OS-level capture when no CDP page is
            # attached — that is the operator's desktop, never evidence to keep.
            fallback = shot.get("path")
            if fallback:
                Path(str(fallback)).unlink(missing_ok=True)
            raise OperatorError("no CDP page to preview; the profile's browser is not attached")
        if shot.get("ok"):
            self.last_preview_path = str(shot.get("path") or out or "")
        visible = str(await self._eval(
            "(document.body && document.body.innerText || '').trim().slice(0, 400)") or "")
        return f"{title}\n{visible}".strip()

    async def submit(self, selector: str) -> None:
        before = await self.current_url()
        clicked = await self._eval(
            "(() => {"
            f" const el = document.querySelector({json.dumps(selector)});"
            " if (!el) return 'missing';"
            " if (el.form && typeof el.form.requestSubmit === 'function') el.form.requestSubmit(el);"
            " else el.click();"
            " return 'ok';"
            "})()")
        if clicked != "ok":
            raise OperatorError(f"the reviewed submit button '{selector}' is not on the page")
        # Wait for the navigation the submit causes (bounded; a same-page
        # confirmation is legitimate, so a timeout is not an error).
        deadline = time.monotonic() + self.settle_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            try:
                if await self.current_url() != before:
                    break
            except OperatorError:
                continue  # the page is mid-navigation

    async def current_url(self) -> str:
        return str(await self._eval("location.href") or "")

    async def page_text(self) -> str:
        return str(await self._eval(
            "(document.body && document.body.innerText || '').slice(0, 20000)") or "")

    async def inspect_form(self) -> dict[str, Any]:
        """Every form control on the current page, read-only — a review's raw material.

        Nothing is filled, clicked or submitted, and no cookie or storage is read.
        """
        raw = await self._eval(_INSPECT_JS)
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError as exc:
            raise OperatorError(f"the form inspector returned unreadable data: {exc}") from exc
        if not isinstance(data, dict):
            raise OperatorError("the form inspector returned no data")
        return data


# Read-only page script for :meth:`CdpFormOperator.inspect_form`. A selector is the
# element id, else ``tag[name="…"]``, else a ``nth-of-type`` path — and only one
# that matches exactly one element is kept.
_INSPECT_JS = r"""
(() => {
  const unique = s => { try { return document.querySelectorAll(s).length === 1; } catch (e) { return false; } };
  const path = el => {
    const parts = [];
    for (let node = el; node && node.nodeType === 1 && node !== document.body; node = node.parentElement) {
      const tag = node.tagName.toLowerCase();
      const same = [...(node.parentElement ? node.parentElement.children : [])].filter(c => c.tagName === node.tagName);
      parts.unshift(same.length > 1 ? tag + ':nth-of-type(' + (same.indexOf(node) + 1) + ')' : tag);
    }
    return 'body > ' + parts.join(' > ');
  };
  const selector = el => {
    if (el.id && window.CSS && unique('#' + CSS.escape(el.id))) return '#' + CSS.escape(el.id);
    if (el.name) {
      const s = el.tagName.toLowerCase() + '[name=' + JSON.stringify(el.name) + ']';
      if (unique(s)) return s;
    }
    return path(el);
  };
  const label = el => {
    if (el.labels && el.labels.length) return el.labels[0].innerText.trim().slice(0, 120);
    return (el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').trim().slice(0, 120);
  };
  const skip = new Set(['hidden', 'submit', 'button', 'image', 'reset']);
  const fields = [...document.querySelectorAll('input, textarea, select')]
    .filter(el => !skip.has((el.getAttribute('type') || '').toLowerCase()))
    .map(el => ({
      tag: el.tagName.toLowerCase(),
      type: (el.getAttribute('type') || (el.tagName === 'TEXTAREA' ? 'textarea' : el.tagName === 'SELECT' ? 'select' : 'text')).toLowerCase(),
      name: el.name || '', id: el.id || '', label: label(el),
      required: !!el.required, multiple: !!el.multiple, selector: selector(el),
    }));
  const submits = [...document.querySelectorAll('button[type=submit], input[type=submit], form button:not([type])')]
    .map(el => ({ selector: selector(el), text: (el.innerText || el.value || '').trim().slice(0, 60) }));
  const html = document.documentElement.innerHTML.slice(0, 500000);
  return JSON.stringify({
    url: location.href, title: document.title, forms: document.forms.length, fields, submits,
    challenge: /captcha|recaptcha|hcaptcha|turnstile|cf-challenge/i.test(html),
  });
})()
"""
