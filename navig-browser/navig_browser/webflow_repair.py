"""Bounded, model-free locator repair for a recorded Webflow whose site changed.

Phase D of Webflows. When a step fails ``not_found`` / ``ambiguous`` because the site
renamed a test id, a button's text or an element id, the runner may re-observe the page and
try a small, ordered set of repaired locators — each one TESTED live by the same matcher the
runner replays with (must resolve to exactly one visible element, or it is discarded). No
model, no guess: a proposal is either provable on this page or it is not offered.

Rules that keep it bounded and permission-preserving:

* **Locators only.** A repair replaces the step's locator keys — never ``url``, ``value``,
  ``expect``, params or origins. It cannot move the run to another site or type something
  new; every replay still fails closed at the origin check afterwards.
* **One attempt per step**, and the run caps total repairs (the runner owns that budget).
* **Ordered, weakest-first:** an exact-but-drifted identity (name / test id / id tokens) is
  preferred over a structural one ("the only button on the page"), because the former says
  *this element* and the latter only says *the only candidate*.
* Every accepted repair carries its evidence (``why``), which the run report, the incident
  log and the saved revision repeat.

Pure by design: :func:`propose` takes descriptors and returns proposals with no browser, so
the rules are unit-testable; :func:`repair` combines observation + proposal + live
verification and needs a page plus the runner's own ``match`` callable.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Callable

MAX_PROPOSALS = 5
#: Only this many descriptor characters feed a text comparison (noise bound).
MAX_TEXT = 120

_TOKEN = re.compile(r"[a-z0-9]+")

#: The step keys a repair may produce (never url/value/expect/...).
REPAIRABLE = ("role", "name", "testid", "css", "has_text", "xpath", "nth")


@dataclass(frozen=True)
class Proposal:
    """One repaired locator and the evidence that it could be the renamed element."""

    locator: dict[str, Any]
    why: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def _tokens(s: Any) -> set[str]:
    return set(_TOKEN.findall(_norm(s)))


def _overlap(a: str, b: str) -> bool:
    """True when the two names share an identity token (``next`` / ``next-step``)."""
    ta, tb = _tokens(a), _tokens(b)
    return any(t in tb for t in ta)


def _base(step: dict[str, Any]) -> dict[str, Any]:
    """The step's primary locator as it was recorded."""
    return {k: step[k] for k in REPAIRABLE if k in step and step[k] is not None}


def propose(step: dict[str, Any], elements: list[dict[str, Any]]) -> list[Proposal]:
    """Ordered repaired locators for a step the page no longer matches — or none.

    *elements* describes the page as :func:`observe` saw it: each with ``role``, ``name``,
    ``testid`` (any ``data-test*`` attribute), ``id``, ``text`` and ``nth`` (1-based index
    among elements of the same role). Only visible elements belong in it, so "unique on the
    page" means uniquely visible.
    """
    loc = _base(step)
    role = _norm(loc.get("role"))
    out: list[Proposal] = []
    seen: list[dict[str, Any]] = []

    def add(found: dict[str, Any], why: str) -> None:
        # Never propose back the locator the matcher just failed on (exact equality).
        # Dropping stale keys is the point of later proposals, so a subset is still new.
        if found == loc or any(found == s for s in seen) or len(out) >= MAX_PROPOSALS:
            return
        seen.append(found)
        out.append(Proposal(locator=found, why=why))

    # 1 — the same identity, drifted (name): role + the name the element has NOW.
    if role and loc.get("name"):
        want, anchors = _norm(loc["name"]), loc["name"].strip()
        if len(want) >= 3:
            for el in elements:
                if _norm(el.get("role")) != role:
                    continue
                have = _norm(el.get("name"))
                if not have:
                    continue
                if have == want:
                    add({"role": role, "name": el["name"]},
                        f"the name now reads “{el['name']}” (same words)")
                    break
            else:
                for el in elements:
                    if _norm(el.get("role")) != role:
                        continue
                    have = _norm(el.get("name"))
                    if have and len(have) >= 3 and (want in have or have in want):
                        add({"role": role, "name": el["name"]},
                            f"the name drifted from “{anchors}” to “{el['name']}” (still contains it)")
                        break

    # 2 — the test id renamed but recognisable (next → next-step).
    if loc.get("testid"):
        for el in elements:
            have = el.get("testid") or ""
            if have and _overlap(loc["testid"], have) and have != loc["testid"]:
                add({"testid": have}, f"the test id “{loc['testid']}” became “{have}”")
                break

    # 3 — the element id behind a `#id` css (the Dock records `#next` when it exists).
    if loc.get("css") and re.fullmatch(r"#[^\s>+~()\[\]:]+", str(loc["css"])):
        old_id = str(loc["css"])[1:]
        for el in elements:
            have = el.get("id") or ""
            if have and have != old_id and _overlap(old_id, have):
                add({"css": f"#{_escape_css(have)}"},
                    f"the id “{old_id}” became “{have}”")
                break

    # 4 — position, the one structural signal the recording actually carries: only when a
    # `nth` was recorded does "still the nth <role>" say something about THIS element. A
    # plain "the only <role> on the page" would repair an unrelated, never-matching name to
    # whatever lone button exists — a guess, and exactly what this module never makes. When
    # no identity and no position survive, returning nothing lets the run fail closed.
    if role and loc.get("nth"):
        same = [el for el in elements if _norm(el.get("role")) == role]
        nth = int(loc["nth"])
        if same and 1 <= nth <= len(same):
            add({"role": role, "nth": nth},
                f"the {role} at position {nth} of {len(same)} still exists")

    return out


def _escape_css(ident: str) -> str:
    """Minimal CSS identifier escaping for `#…` (ids with `:`/`.` etc.)."""
    return re.sub(r"([^\w-])", r"\\\1", ident)


async def observe(page: Any) -> list[dict[str, Any]]:
    """Visible elements with enough identity to propose a renamed locator.

    One ``page.evaluate``: role (explicit or implicit for common tags), accessible-ish name
    (aria-label → labelledby → label[for] → wrapping label → placeholder/title → text), the
    first ``data-test*`` attribute, the id, and the 1-based position among same-role peers.
    """
    return await page.evaluate(
        """() => {
        const INTERACTIVE = new Set(['a','button','input','select','textarea','summary','details','option']);
        const INPUT_ROLE = {button:'button', submit:'button', reset:'button', checkbox:'checkbox', radio:'radio',
                            range:'slider', number:'spinbutton', search:'searchbox'};
        const IMPLICIT = {a:'link', h1:'heading', h2:'heading', h3:'heading', h4:'heading', h5:'heading', h6:'heading',
                          main:'main', nav:'navigation', form:'form', dialog:'dialog', img:'img', li:'listitem',
                          table:'table', output:'status', summary:'button', select:'combobox', textarea:'textbox'};
        const clean = (s, max) => String(s || '').replace(/\\s+/g, ' ').trim().slice(0, max);
        const roleOf = (el) => {
            const explicit = (el.getAttribute('role') || '').trim().split(/\\s+/)[0];
            if (explicit) return explicit;
            const tag = el.tagName.toLowerCase();
            if (tag === 'input') return INPUT_ROLE[(el.type || 'text').toLowerCase()] || 'textbox';
            if (tag === 'a' && !el.hasAttribute('href')) return '';
            if (el.isContentEditable) return 'textbox';
            return IMPLICIT[tag] || '';
        };
        const nameOf = (el, role) => {
            const aria = el.getAttribute('aria-label');
            if (aria) return clean(aria, 100);
            const by = el.getAttribute('aria-labelledby');
            if (by) {
                const t = by.split(/\\s+/).map((id) => (document.getElementById(id) || {}).textContent || '').join(' ');
                if (t.trim()) return clean(t, 100);
            }
            const tag = el.tagName.toLowerCase();
            if (tag === 'input' || tag === 'textarea' || tag === 'select') {
                if (el.id) {
                    const lab = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
                    if (lab && (lab.textContent || '').trim()) return clean(lab.textContent, 100);
                }
                const wrap = el.closest('label');
                if (wrap && (wrap.textContent || '').trim()) return clean(wrap.textContent, 100);
                if (tag === 'input' && ['button','submit','reset'].includes((el.type || '').toLowerCase())) return clean(el.value, 100);
                return clean(el.getAttribute('placeholder') || el.getAttribute('title') || el.name, 100);
            }
            return clean(el.innerText || el.textContent, role === 'heading' ? 120 : 80)
                || clean(el.getAttribute('title'), 80);
        };
        const visible = (el) => {
            const r = el.getBoundingClientRect();
            if (r.width < 1 || r.height < 1) return false;
            const s = getComputedStyle(el);
            return s.visibility !== 'hidden' && s.display !== 'none' && Number(s.opacity) !== 0 && !el.closest('[hidden]');
        };
        const out = [];
        const seenRole = {};
        for (const el of document.body.querySelectorAll('*')) {
            const tag = el.tagName.toLowerCase();
            const role = roleOf(el);
            const interesting = role || INTERACTIVE.has(tag) || el.isContentEditable;
            if (!interesting || !visible(el)) continue;
            seenRole[role] = (seenRole[role] || 0) + 1;
            out.push({
                role: role || tag,
                name: nameOf(el, role || tag),
                testid: ['data-testid','data-test-id','data-test','data-qa'].map((a) => el.getAttribute(a)).find(Boolean) || '',
                id: el.id || '',
                text: clean(el.innerText || el.textContent, 120),
                nth: seenRole[role || tag],
            });
        }
        return out;
    }"""
    )


#: Page markers meaning "a human must act here". Detection and classification ONLY: this
#: never solves, spoofs or auto-fills a challenge — a verification is the person's to do,
#: and the run's whole job is to pause with that truth instead of pretending or guessing.
CHALLENGE_JS = """() => {
        const text = ((document.body && document.body.innerText) || '').slice(0, 4000).toLowerCase();
        const title = (document.title || '').toLowerCase();
        const url = location.href.toLowerCase();
        const has = (sel) => { try { return !!document.querySelector(sel); } catch { return false; } };
        if (has('.g-recaptcha, .h-captcha, [data-sitekey], iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'))
            return 'CAPTCHA';
        if (has('input[autocomplete="one-time-code"], input[name*="otp"], input[id*="otp"], input[name*="totp"]'))
            return 'MFA code prompt';
        if (/verify you are human|verify your identity|confirm you.?re human|checking your browser|unusual traffic|are you a robot/.test(`${text} ${title}`))
            return 'human verification';
        if (/captcha|recaptcha/.test(url)) return 'CAPTCHA';
        return null;
    }"""


async def detect_challenge(page: Any) -> str | None:
    """``'CAPTCHA' | 'MFA code prompt' | 'human verification'`` — or ``None``.

    Lets a blocked run pause as ``needs_user`` with the real reason (Phase E's pause)
    instead of failing as a missing element. Deliberately narrow: it reports what the
    page shows and never interacts with it.
    """
    try:
        return await page.evaluate(CHALLENGE_JS) or None
    except Exception:  # noqa: BLE001 — a probe must not fail the failure path
        return None


async def repair(page: Any, step: dict[str, Any], match: Callable[[dict[str, Any]], Any]) -> tuple[dict[str, Any], Proposal] | None:
    """The first proposed locator that matches EXACTLY ONE visible element right now.

    *match* is the runner's own resolver (``_match``): the repaired locator passes through
    the identical rules replay will use, so "accepted here" means "works at replay".
    Returns ``(repaired_step, proposal)`` or ``None`` — never a guess.
    """
    elements = await observe(page)
    for proposal in propose(step, elements):
        kind, _el, _n = await match(proposal.locator)
        if kind == "one":
            repaired = {**step}
            for key in list(repaired):
                if key in REPAIRABLE:
                    repaired.pop(key)
            repaired.update(proposal.locator)
            # The recorded fallbacks failed already; the repaired locator is the new primary.
            repaired.pop("fallbacks", None)
            return repaired, proposal
    return None
