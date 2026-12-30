"""Layer 1 + Layer 2: decide whether one message carries a code, and which token it is.

The cascade is deliberately boring: a sender template first (cheap, near-perfect),
then every code-shaped token scored by *context* — subject match, anchor proximity,
isolation, template — with disqualifiers for the numbers that are not codes (amounts,
order ids, tracking numbers, phone numbers, years, footer ids).

The output is never "the answer": it is a ranked list plus a decision
(``autofill`` / ``present`` / ``refuse`` / ``ignore``). The gates
(:mod:`navig_email.otp.gates`) are what turn a decision into an action, and they can
still refuse it. Ambiguity is answered with ``present`` — never with a guess.

No I/O, no model, no network: the same message always gives the same result.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from . import regexes
from .fingerprints import Template, TemplateStore

AUTOFILL_AT = 0.90
PRESENT_AT = 0.55
AMBIGUITY_GAP = 0.10

#: Subject shapes that are status mail, never a sign-in code. Repository and CI
#: notifications carry run ids, PR numbers and issue numbers — digit runs that look
#: exactly like a one-time code but are never typed into anything.
_NOTIFICATION_SUBJECTS = (
    re.compile(r"^\[[^\]/]+/[^\]]+\]", re.IGNORECASE),  # [org/repo] …
    re.compile(r"\brun (?:failed|started|cancelled|canceled|succeeded)\b", re.IGNORECASE),
    re.compile(r"\b(?:build|deploy|workflow|pipeline) (?:failed|succeeded)\b", re.IGNORECASE),
    re.compile(r"\bworkflow run\b", re.IGNORECASE),
    re.compile(r"\bpull request\b", re.IGNORECASE),
    re.compile(r"\bissue #\d+\b", re.IGNORECASE),
    re.compile(r"\b(?:PR|MR) #\d+\b", re.IGNORECASE),  # "… (PR #2110)"
)

#: Reply/forward prefixes a thread adds in front of the original subject. A review comment
#: on a PR arrives as "Re: [org/repo] … (PR #2110)", and the anchored `[org/repo]` shape
#: missed it — the PR number then rang as a one-time code (2026-12-02).
_REPLY_PREFIX = re.compile(r"^\s*(?:(?:re|fwd?|fw|aw|wg|tr|sv|vs|ответ|отв)\s*(?:\[\d+\])?\s*:\s*)+", re.IGNORECASE)


def notification_reason(subject: str) -> str:
    """Why *subject* is a status notification rather than a sign-in code, else ``""``.

    Refused before scoring, not merely outranked: no number in a CI failure notice is
    worth a text message, a filled field or a priority card.
    """
    bare = _REPLY_PREFIX.sub("", subject)
    for pattern in _NOTIFICATION_SUBJECTS:
        if pattern.search(bare):
            return f"status notification ({pattern.pattern})"
    return ""

#: Text window either side of a token that counts as "its context".
CONTEXT = 110

#: Evidence that ties a token to signing in. A digit run with none of these is just a
#: number — a card's last four, a coupon, a newsletter id — however well it scores on
#: shape and position (2026-11-27: KLM, AliExpress and Google Pay mail all reached
#: ``present`` on shape alone).
_CONTEXT_EVIDENCE = ("in-subject", "anchor:", "template:", "sender-template-shape")


#: Prose that makes a link a sign-in link (the code anchors are about codes, not links).
_SIGN_IN = re.compile(
    r"\b(?:sign[- ]?in|log[- ]?in|magic link|se connecter|anmelden|einloggen|"
    r"iniciar sesi[oó]n|accedi|войти)\b",
    re.IGNORECASE,
)


def _has_context(candidate: Candidate) -> bool:
    return any(e.startswith(_CONTEXT_EVIDENCE) for e in candidate.evidence)


@dataclass
class Candidate:
    """One ranked code candidate, safe to display (``value`` is hot, ``masked`` is not)."""

    value: str
    shape: str
    score: float
    evidence: list[str] = field(default_factory=list)

    @property
    def masked(self) -> str:
        return regexes.mask_code(self.value)

    def to_public(self) -> dict[str, Any]:
        """What may leave the process for display or audit: never the raw value."""
        return {"masked": self.masked, "shape": self.shape, "score": round(self.score, 3)}


@dataclass
class Extraction:
    """The extractor's whole verdict for one message."""

    decision: str  # autofill | present | refuse | ignore
    kind: str = ""  # code | magic_link
    candidates: list[Candidate] = field(default_factory=list)
    reason: str = ""
    template_hit: str = ""
    expires_in_min: int | None = None
    magic_links: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)

    @property
    def top(self) -> Candidate | None:
        return self.candidates[0] if self.candidates else None

    @property
    def value(self) -> str:
        return self.top.value if self.top else ""

    def to_public(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "kind": self.kind,
            "candidates": [c.to_public() for c in self.candidates],
            "reason": self.reason,
            "template_hit": self.template_hit,
            "expires_in_min": self.expires_in_min,
            "magic_links": len(self.magic_links),
            "languages": self.languages,
        }


def message_text(msg: dict[str, Any]) -> str:
    """Subject first (a code there is the strongest signal), then the plain body."""
    subject = str(msg.get("subject") or "")
    body = str(msg.get("body") or "")
    if not body:
        body = str(msg.get("snippet") or "")
    return f"{subject}\n{body}" if subject else body


def _is_isolated(text: str, start: int, end: int) -> bool:
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    line = text[line_start : line_end if line_end != -1 else len(text)].strip()
    return line == text[start:end]


def _score(
    candidate: Candidate,
    *,
    subject: str,
    text: str,
    start: int,
    end: int,
    template: Template | None,
) -> None:
    window = text[max(0, start - CONTEXT) : end + CONTEXT]
    score = candidate.score
    evidence = candidate.evidence

    if candidate.value in subject:
        score += 0.30
        evidence.append("in-subject")
    anchor = regexes.anchor_hit(window)
    if anchor:
        score += 0.20
        evidence.append(f"anchor:{anchor}")
    if _is_isolated(text, start, end):
        score += 0.10
        evidence.append("isolated-line")
    if template is not None:
        score += 0.15 if template.shape == candidate.shape else 0.05
        evidence.append(f"template:{template.sender_domain}")
        if template.anchor and template.anchor.lower() in window.lower():
            score += 0.05
            evidence.append("template-anchor")
    if candidate.shape == "digits" and len(candidate.value) == 6:
        score += 0.05
        evidence.append("six-digits")

    # Real codes sit above the fold; support numbers, client codes and legal ids sit in
    # the footer. Position is the cheapest signal that separates them.
    position = end / max(1, len(text))
    if position <= 0.40:
        score += 0.08
        evidence.append("early")
    elif position >= 0.75:
        score -= 0.15
        evidence.append("-late")

    for signal in regexes.negative_signals(window):
        score -= 0.45
        evidence.append(f"-{signal}")
    if regexes.in_footer(text, end):
        score -= 0.20
        evidence.append("-footer")
    candidate.score = round(max(0.0, min(1.0, score)), 3)


def extract(
    msg: dict[str, Any],
    *,
    templates: TemplateStore | None = None,
    now: datetime | None = None,
) -> Extraction:
    """Rank the code candidates in *msg* and decide what to do with them."""
    subject = str(msg.get("subject") or "")
    text = message_text(msg)
    # A token inside a URL is a link parameter, not a code to type.
    scan = regexes.mask_urls(text)
    store = templates if templates is not None else TemplateStore.with_seeds()
    notice = notification_reason(subject)
    if notice:
        out = Extraction(decision="ignore")
        out.reason = notice
        out.languages = regexes.languages(text)
        return out
    sender_domain = _sender_domain(msg)
    template = store.match(sender_domain, subject)

    out = Extraction(decision="ignore")
    out.template_hit = template.sender_domain if template is not None else ""
    out.languages = regexes.languages(text)
    out.expires_in_min = regexes.expiry_minutes(text)

    seen: set[str] = set()
    for token, start, end in regexes.tokenise(scan):
        shape = regexes.classify(token)
        if shape is None:
            continue
        if regexes.is_year(token) or regexes.neighbour_digits(scan, start, end):
            continue
        if token in seen:
            continue
        # "#2110" is a reference — a PR, an issue, an order, a ticket — and nobody types it
        # into a sign-in form. Only an explicit code anchor right beside it outweighs that.
        if start > 0 and scan[start - 1] == "#" and not regexes.anchor_hit(
            scan[max(0, start - 40) : end + 40]
        ):
            continue
        seen.add(token)
        candidate = Candidate(value=token, shape=shape[0], score=shape[1])
        if template is not None and template.shape == candidate.shape:
            candidate.evidence.append("sender-template-shape")
        _score(candidate, subject=subject, text=scan, start=start, end=end, template=template)
        out.candidates.append(candidate)

    out.candidates.sort(key=lambda c: c.score, reverse=True)
    out.magic_links = regexes.find_magic_links(text)

    # A link is only a sign-in link when the mail talks about signing in: a deal alert's
    # "manage alerts?require_auth=1" carries "auth" in its URL and nothing else.
    prose = regexes.mask_urls(text)
    if out.magic_links and not (regexes.anchor_hit(prose) or _SIGN_IN.search(prose)):
        out.magic_links = []

    if not out.candidates:
        if out.magic_links:
            out.decision = "present"
            out.kind = "magic_link"
            out.reason = "no code, but an authentication link"
        else:
            out.reason = "no code-shaped token"
        return out

    top = out.candidates[0]
    out.kind = "code"
    if top.score < PRESENT_AT:
        out.decision = "ignore"
        out.reason = "below the presentation threshold"
        return out
    if not _has_context(top):
        out.decision = "ignore"
        out.reason = "a number with no sign-in context"
        return out

    # A sign-in alert says "we never ask for your verification code" next to its postal address.
    # Only something laid out like a code is one there.
    if regexes.SECURITY_SUBJECT.search(subject) and not any(
        e.startswith(("in-subject", "isolated-line", "template", "sender-template", "six-digits"))
        for e in top.evidence
    ):
        out.kind = ""
        out.reason = "a number in a security alert, not a code"
        return out

    ambiguous = (
        len(out.candidates) > 1
        and out.candidates[1].score >= PRESENT_AT
        and (top.score - out.candidates[1].score) < AMBIGUITY_GAP
    )
    if top.score >= AUTOFILL_AT and not ambiguous:
        out.decision = "autofill"
        out.reason = "high-confidence single candidate"
    elif ambiguous:
        out.decision = "present"
        out.reason = "more than one plausible code"
    else:
        out.decision = "present"
        out.reason = "plausible but not certain"
    return out


def _sender_domain(msg: dict[str, Any]) -> str:
    raw = str(msg.get("from") or "")
    match = re.search(r"@([A-Za-z0-9.-]+)", raw)
    return match.group(1).lower().strip(".") if match else ""


def best_sender_domain(msg: dict[str, Any]) -> str:
    """The From domain, falling back to the Return-Path/Reply-To domain."""
    domain = _sender_domain(msg)
    if domain:
        return domain
    headers = msg.get("headers") or {}
    for key in ("reply-to", "return-path", "sender"):
        raw = str(headers.get(key) or "") if isinstance(headers, dict) else ""
        match = re.search(r"@([A-Za-z0-9.-]+)", raw)
        if match:
            return match.group(1).lower().strip(".")
    return ""


def expiry_at(msg: dict[str, Any], extraction: Extraction, *, now: datetime | None = None) -> datetime | None:
    """When the code stops being worth entering: the mail's own TTL, else 10 minutes."""
    base = now or datetime.now(timezone.utc)
    received = msg.get("date")
    if isinstance(received, str) and received:
        try:
            base = datetime.fromisoformat(received.replace("Z", "+00:00"))
        except ValueError:
            pass
    minutes = extraction.expires_in_min
    return base + timedelta(minutes=minutes if minutes and 0 < minutes <= 60 else 10)
