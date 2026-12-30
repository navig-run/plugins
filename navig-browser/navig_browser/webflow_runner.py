"""Webflow runner — replay a recorded ``navig.webflow/1`` procedure on a Playwright page.

The headless twin of the NAVIG Dock's in-browser replay (``background/webflows.js``): same
document, same locator semantics, no model in the loop.

* A locator must match **exactly one visible element** (or name ``nth``); zero is
  ``not_found``, several is ``ambiguous`` — nothing is clicked on a guess. The step's
  ``fallbacks`` are tried in order, and the report says which locator worked.
* Synchronisation is by observed condition — an element appearing / going, the URL
  changing — polled until the step's timeout, never a fixed sleep between steps.
* The page must stay inside the flow's ``origins``: checked before every ``navigate`` and
  after every step. Leaving them stops the run (category ``origin``).
* The first failing step stops the run. ``assert`` steps are the success criteria: the run
  is ``verified`` only when every step passed and the flow has at least one check;
  ``completed`` when every step passed but nothing proved the outcome (the Dock's rule).
* Parameter values never appear in the report; secret values are scrubbed from errors.
* A secret param named in ``vault_params`` is not passed in: its fill step asks
  ``secret_provider(param, page_url)`` for the value just in time, on the page it is going
  into (the provider enforces origin + domain binding and may refuse with
  :class:`StepFailed` — category ``denied`` / ``no_credential`` — failing the step closed).

navig-browser runs without navig, so this module does not validate: callers pass a
document already normalized by :func:`navig.webflows.validate_webflow` and the values
resolved by :func:`navig.webflows.resolve_params`. (No CLI drives it yet — the headless
path is a later phase; today the Dock replays in the user's own Chrome.)
"""

from __future__ import annotations

import asyncio
import re
import time
from navig_browser import webflow_repair
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlsplit

DEFAULT_TIMEOUT_MS = 10_000
_POLL_S = 0.05
_PARAM_REF = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
_WHOLE_REF = re.compile(r"^\{\{\s*([A-Za-z0-9_]+)\s*\}\}$")
_LOCATOR_KEYS = ("role", "name", "testid", "css", "has_text", "xpath", "nth")


class StepFailed(Exception):
    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


@dataclass
class StepResult:
    index: int
    id: str
    action: str
    ok: bool
    ms: int
    locator: int | None = None  # 0 = primary, n = fallback n
    category: str | None = None
    error: str | None = None
    #: The challenge class when a failure was reclassified (navig.webflows.headless).
    challenge: str | None = None
    #: When a step succeeded through a repair: {from, to, why} — the evidence.
    repaired: dict[str, Any] | None = None


@dataclass
class RunReport:
    status: str  # verified | completed | failed | stopped | needs_user (mapped by the host)
    steps: list[StepResult] = field(default_factory=list)
    final_url: str = ""
    ms: int = 0
    repairs: list[dict[str, Any]] = field(default_factory=list)
    start_index: int = 0  # resumed runs: steps before this were done in an earlier run
    start_url: str = ""   # …and the page they left off at (start_url of THIS run)

    @property
    def failed(self) -> StepResult | None:
        return next((s for s in self.steps if not s.ok), None)

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "final_url": self.final_url, "ms": self.ms,
                "repairs": self.repairs, "start_index": self.start_index, "start_url": self.start_url,
                "steps": [asdict(s) for s in self.steps]}


def _origin(url: str) -> str | None:
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    default = 443 if p.scheme == "https" else 80
    return f"{p.scheme}://{p.hostname.lower()}" + (f":{port}" if port and port != default else "")


def resume_boundary(doc: dict[str, Any], page_url: str, steps_before: int) -> int:
    """The last completed step (< steps_before) whose recorded postcondition the restored
    page still shows — the boundary between "earlier pages, gone" and "this page".
    Pure: no browser, so the resume rules are unit-testable."""
    boundary = -1
    for j in range(steps_before):
        exp = (doc["steps"][j] if j < len(doc["steps"]) else {}).get("expect") or {}
        if exp.get("url_contains") and str(exp["url_contains"]) in page_url:
            boundary = j
    return boundary


def resume_verdict(doc: dict[str, Any], index: int, boundary: int, page_url: str) -> tuple[str, str]:
    """("skip" | "restore" | "stale", why) for a completed step of a resumed run.

    * skip    — its outcome is proven on the restored page (index <= boundary), or it
                belongs to an earlier page that is gone;
    * restore — an idempotent step (fill / select / wait_for / assert) on THIS page: the
                fresh browser lost its state, so it is re-executed (safe by nature);
    * stale   — a completed action whose effect can be neither shown nor safely redone.
                The run fails with that word: never re-click, never skip silently.
    """
    step = doc["steps"][index] if index < len(doc["steps"]) else {}
    action = step.get("action")
    restorable = action in ("fill", "select", "wait_for", "assert")
    same_start = bool(page_url) and _url_key(page_url) == _url_key(doc["start_url"])
    if index <= boundary:
        return "skip", "its recorded outcome is visible on the restored page"
    if restorable:
        if boundary < 0 and not same_start:
            return "stale", ("the restored page matches no recorded outcome — "
                             "run it fresh, without --resume")
        return "restore", "this page still holds the step; re-applying it is idempotent"
    return "stale", (f"cannot prove step {index + 1} ({action}) completed on the restored page — "
                     "run it fresh, without --resume")


def _url_key(url: str) -> str:
    """scheme://host[:port] + path — the page identity a resume compares (no query/fragment)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https"):
        return ""
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def _sub(value: Any, values: dict[str, Any]) -> Any:
    if not isinstance(value, str):
        return value
    whole = _WHOLE_REF.match(value)
    if whole and whole.group(1) in values:
        return values[whole.group(1)]
    return _PARAM_REF.sub(lambda m: str(values.get(m.group(1), m.group(0))), value)


def _css_str(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


class WebflowRunner:
    """``await WebflowRunner(page).run(doc, values)`` — *page* is a Playwright page, or
    anything with a ``.page`` attribute (a started :class:`BrowserController`)."""

    def __init__(self, page: Any):
        self.page = getattr(page, "page", None) or page
        self._values: dict[str, Any] = {}
        self._vault: set[str] = set()
        self._secret_provider: Callable[[str, str], Awaitable[str]] | None = None
        self._secrets: list[str] = []

    # ── locators ───────────────────────────────────────────────────────────────

    def _candidates(self, loc: dict[str, Any], exact: bool) -> Any:
        page = self.page
        loc = {k: (_sub(v, self._values) if k != "nth" else v) for k, v in loc.items()}
        if loc.get("role"):
            if loc.get("name") is None:
                return page.get_by_role(loc["role"])
            return page.get_by_role(loc["role"], name=loc["name"], exact=exact)
        if loc.get("testid"):
            v = _css_str(loc["testid"])
            return page.locator(f"[data-testid={v}],[data-test-id={v}],[data-test={v}],[data-qa={v}]")
        if loc.get("css"):
            return page.locator(loc["css"])
        if loc.get("has_text"):
            return page.get_by_text(loc["has_text"], exact=exact)
        if loc.get("xpath"):
            return page.locator(f"xpath={loc['xpath']}")
        raise StepFailed("invalid", "a step has no locator")

    async def _visible(self, base: Any) -> list[Any]:
        n = min(await base.count(), 50)
        out = []
        for i in range(n):
            el = base.nth(i)
            if await el.is_visible():
                out.append(el)
        return out

    async def _match(self, loc: dict[str, Any]) -> tuple[str, Any, int]:
        """('one', element, n) · ('none', None, 0) · ('many', None, n) for one locator now.

        Exact name / text first, then substring — the page reader's rule in the Dock."""
        for exact in (True, False):
            if not exact and not (loc.get("name") or loc.get("has_text")):
                break
            found = await self._visible(self._candidates(loc, exact))
            if not found:
                continue
            if loc.get("nth"):
                idx = int(loc["nth"]) - 1
                return ("one", found[idx], len(found)) if idx < len(found) else ("none", None, len(found))
            if len(found) == 1:
                return "one", found[0], 1
            return "many", None, len(found)
        return "none", None, 0

    async def _resolve(self, step: dict[str, Any], deadline: float) -> tuple[Any, int]:
        """The one element the step targets (primary, else the first fallback that
        matches exactly one), waiting for it to appear until *deadline*."""
        primary = {k: step[k] for k in _LOCATOR_KEYS if k in step}
        chain = [primary, *step.get("fallbacks", [])]
        ambiguous = 0
        while True:
            for i, loc in enumerate(chain):
                try:
                    kind, el, n = await self._match(loc)
                except StepFailed:
                    raise
                except Exception:  # noqa: BLE001 — mid-navigation: the context was destroyed
                    kind, el, n = "none", None, 0
                if kind == "one":
                    return el, i
                if kind == "many":
                    ambiguous = max(ambiguous, n)
            if time.monotonic() >= deadline:
                if ambiguous:
                    raise StepFailed("ambiguous", f"{ambiguous} elements match {self._describe(primary)} — add nth or a more specific locator")
                raise StepFailed("not_found", f"nothing visible matches {self._describe(primary)} (or its {len(chain) - 1} fallbacks)")
            await asyncio.sleep(_POLL_S)

    @staticmethod
    def _describe(loc: dict[str, Any]) -> str:
        return " ".join(f"{k}={loc[k]!r}" for k in _LOCATOR_KEYS if k in loc)

    async def _condition(self, cond: dict[str, Any], deadline: float, *, category: str) -> None:
        """Wait until *cond* (url_contains and/or a locator, ``gone``) holds."""
        has_loc = any(k in cond for k in _LOCATOR_KEYS if k not in ("name", "nth"))
        loc = {k: cond[k] for k in _LOCATOR_KEYS if k in cond}
        while True:
            ok = True
            if cond.get("url_contains") and cond["url_contains"] not in self.page.url:
                ok = False
            if ok and has_loc:
                try:
                    kind, _, _ = await self._match(loc)
                except Exception:  # noqa: BLE001
                    kind = "error"
                ok = kind == "none" if cond.get("gone") else kind in ("one", "many")
            if ok:
                return
            if time.monotonic() >= deadline:
                what = " and ".join(filter(None, [
                    f"url containing {cond['url_contains']!r}" if cond.get("url_contains") else "",
                    (("no " if cond.get("gone") else "") + self._describe(loc)) if has_loc else "",
                ]))
                raise StepFailed(category, f"still waiting for {what}")
            await asyncio.sleep(_POLL_S)

    # ── one step ───────────────────────────────────────────────────────────────

    async def _step(self, step: dict[str, Any], values: dict[str, Any], origins: list[str]) -> int | None:
        timeout_ms = step.get("timeout_ms", DEFAULT_TIMEOUT_MS)
        deadline = time.monotonic() + timeout_ms / 1000
        action = step["action"]
        used = None
        if action == "navigate":
            url = str(_sub(step["url"], values))
            if _origin(url) not in origins:
                raise StepFailed("origin", f"{_origin(url) or url!r} is not one of this flow's origins")
            await self.page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        elif action in ("click", "fill", "select"):
            el, used = await self._resolve(step, deadline)
            left = max(100, int((deadline - time.monotonic()) * 1000))
            if action == "click":
                await el.click(timeout=left)
            elif action == "select":
                await el.select_option(str(_sub(step["value"], values)), timeout=left)
            else:
                value = _sub(step["value"], values)
                whole = _WHOLE_REF.match(step["value"]) if isinstance(step["value"], str) else None
                if whole and whole.group(1) in self._vault and whole.group(1) not in values:
                    if self._secret_provider is None:
                        raise StepFailed("denied", "this run has no access to the vault")
                    value = await self._secret_provider(whole.group(1), self.page.url)
                    self._secrets.append(str(value))
                tag, typ = await el.evaluate("e => [e.tagName.toLowerCase(), (e.type || '').toLowerCase()]")
                if tag == "select":
                    await el.select_option(str(value), timeout=left)
                elif typ in ("checkbox", "radio"):
                    await el.set_checked(value is True or str(value).lower() in ("true", "1", "on"), timeout=left)
                else:
                    await el.fill(str(value), timeout=left)
        elif action == "key":
            await self.page.keyboard.press(step["keys"])
        elif action in ("wait_for", "assert"):
            await self._condition(step, deadline, category="assertion" if action == "assert" else "timeout")
        else:
            raise StepFailed("invalid", f"unsupported action {action!r}")
        if step.get("expect"):
            exp = step["expect"]
            exp_deadline = time.monotonic() + exp.get("timeout_ms", timeout_ms) / 1000
            await self._condition(exp, exp_deadline, category="timeout")
        return used

    # ── a run ──────────────────────────────────────────────────────────────────

    async def run(
        self,
        doc: dict[str, Any],
        values: dict[str, Any] | None = None,
        *,
        start: bool = True,
        on_step: Callable[[StepResult], Awaitable[None] | None] | None = None,
        cancel: asyncio.Event | None = None,
        vault_params: set[str] | None = None,
        secret_provider: Callable[[str, str], Awaitable[str]] | None = None,
        repair: bool = False,
        max_repairs: int = 3,
        start_index: int = 0,
        start_url: str | None = None,
    ) -> RunReport:
        """Replay the flow. ``repair`` allows bounded locator repair of a FAILED acting step
        (never of a check); ``start_index``/``start_url`` continue an interrupted run — the
        steps before it are skipped, not re-executed, and named in ``start_index``."""
        values = values or {}
        self._values = values
        origins = list(doc["origins"])
        self._vault = {p["name"] for p in doc.get("params", [])
                       if p.get("type") == "secret" and p.get("vault") and p["name"] in (vault_params or set())}
        self._secret_provider = secret_provider
        secrets = self._secrets = [str(values[p["name"]]) for p in doc.get("params", [])
                                   if p.get("type") == "secret" and values.get(p["name"])]

        def scrub(text: str) -> str:
            for s in secrets:
                text = text.replace(s, "•••")
            return text[:500]

        t_run = time.monotonic()
        report = RunReport(status="completed", start_index=start_index,
                           start_url=start_url or (doc["start_url"] if start else ""))
        begin = doc["start_url"] if start_index == 0 else (start_url or doc["start_url"])
        if start:
            if _origin(begin) not in origins:
                report.status = "failed"
                report.steps.append(StepResult(-1, "start", "navigate", False, 0, category="origin",
                                               error="the start address is outside the flow's origins"))
                return report
            await self.page.goto(begin, wait_until="domcontentloaded")
        repairs_left = max_repairs if repair else 0
        # Page-aware resume (Phase E): for steps BEFORE start_index, decide from the
        # restored page what is still true — skip what is proven (its expect holds),
        # RE-EXECUTE what is idempotent and lives on THIS page (a form field the fresh
        # browser no longer carries), and refuse ("stale") when neither can be shown.
        here = (self.page.url if start else begin) or ""
        boundary = resume_boundary(doc, here, start_index) if start_index > 0 else -1
        for i in range(len(doc["steps"])):
            step = doc["steps"][i]
            if i < start_index:
                verdict, why = resume_verdict(doc, i, boundary, here)
                if verdict == "restore":
                    pass  # this page still holds it: fall through to a normal execution
                else:
                    res = StepResult(i, step.get("id", f"s{i + 1}"), step.get("action", ""),
                                     verdict == "skip", 0,
                                     category="skipped" if verdict == "skip" else "stale",
                                     error=None if verdict == "skip" else why)
                    report.steps.append(res)
                    if on_step is not None:
                        maybe = on_step(res)
                        if asyncio.iscoroutine(maybe):
                            await maybe
                    if verdict == "stale":
                        report.status = "failed"
                        break
                    continue
            if cancel is not None and cancel.is_set():
                report.status = "stopped"
                break
            t0 = time.monotonic()
            res = StepResult(i, step.get("id", f"s{i + 1}"), step["action"], True, 0)
            try:
                res.locator = await self._step(step, values, origins)
                here = _origin(self.page.url)
                if here is not None and here not in origins:
                    raise StepFailed("origin", f"the page moved to {here}, outside this flow's origins")
            except StepFailed as exc:
                res.ok, res.category, res.error = False, exc.category, scrub(str(exc))
            except Exception as exc:  # noqa: BLE001 — Playwright timeouts / closed targets
                timeout = type(exc).__name__ == "TimeoutError"
                res.ok, res.category = False, "timeout" if timeout else "page"
                res.error = scrub(str(exc).splitlines()[0] if str(exc) else type(exc).__name__)
            if (not res.ok and repairs_left > 0 and res.category in ("not_found", "ambiguous")
                    and step.get("action") in ("click", "fill", "select")):
                # A ACTING step lost its element to a site change: a bounded, provable
                # repair — observed, proposed, and re-matched with the runner's own rules.
                # A check (assert / wait_for) is NEVER repaired: a repaired check would
                # certify what the page no longer shows.
                got = None
                try:
                    got = await webflow_repair.repair(self.page, step, self._match)
                except Exception:  # noqa: BLE001 — observation failed: keep the honest failure
                    got = None
                if got:
                    rstep, proposal = got
                    try:
                        r_used = await self._step(rstep, values, origins)
                        here = _origin(self.page.url)
                        if here is not None and here not in origins:
                            raise StepFailed("origin", f"the page moved to {here}, outside this flow's origins")
                        res.ok = True
                        res.category = res.error = None
                        res.locator = r_used
                        res.repaired = {"from": {k: step[k] for k in _LOCATOR_KEYS if k in step},
                                        "to": dict(proposal.locator), "why": proposal.why}
                        report.repairs.append({"index": i, "id": res.id, "action": res.action,
                                               **res.repaired})
                        repairs_left -= 1
                    except StepFailed as exc2:
                        res.category, res.error = exc2.category, scrub(str(exc2))
                    except Exception as exc2:  # noqa: BLE001
                        res.category, res.error = "page", scrub(str(exc2).splitlines()[0] if str(exc2) else type(exc2).__name__)
            res.ms = int((time.monotonic() - t0) * 1000)
            report.steps.append(res)
            if on_step is not None:
                maybe = on_step(res)
                if asyncio.iscoroutine(maybe):
                    await maybe
            if not res.ok:
                report.status = "failed"
                break
        if report.status == "completed" and any(s["action"] == "assert" for s in doc["steps"]):
            report.status = "verified"
        report.final_url = self.page.url
        report.ms = int((time.monotonic() - t_run) * 1000)
        return report
