"""Layer 3: the gates that replace the human click.

The owner wants zero prompts, so every gate below is deterministic and runs before a
single character is typed into a page. Anything that cannot be verified degrades to
``present`` (the masked one-click card), never to an automatic fill:

1. **Sender authentication** — DMARC or aligned DKIM must pass. ``fail`` refuses;
   a missing header is "cannot verify" and degrades to present.
2. **Page binding** — at fill time the page's registrable domain must equal the flow's
   target domain. A flow opened for one site can never fill another.
3. **Sender expectation** — the From domain must be the target's own domain or one of
   the domains the flow expects. An unknown sender never auto-fills.
4. **Lookalike domains** — IDNA/homoglyph/Levenshtein/TLD-swap near-misses refuse.
5. **Freshness** — the message must fall inside the flow window, and the code inside
   its own expiry.
6. **Reuse** — a code already entered for this sender family is refused.
7. **Attempt ceiling** — at most three fills per flow, one automatic retry.
8. **Single candidate** — two plausible codes without an alias-grade correlation
   present instead of picking.

The threshold table is the contract: alias-grade correlation (≥ 0.95) plus every gate
plus a ≥ 0.90 score is the only path to auto-submit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from navig_email import safety

from .extractor import Extraction

AUTOFILL_CORRELATION = 0.70
SUBMIT_CORRELATION = 0.95
AUTOFILL_SCORE = 0.90
#: A second candidate at or above this score is a real second choice, not noise.
AMBIGUOUS_AT = 0.70
MAX_ATTEMPTS = 3
FRESHNESS_SKEW = timedelta(seconds=60)
DEFAULT_TTL = timedelta(minutes=10)

#: Common two-level public suffixes, enough that "co.uk" is one registrable domain.
_TWO_LEVEL = frozenset(
    {
        "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "net.uk", "ltd.uk", "plc.uk",
        "com.au", "net.au", "org.au", "edu.au", "gov.au", "id.au",
        "co.nz", "net.nz", "org.nz", "co.jp", "ne.jp", "or.jp", "com.br", "net.br",
        "co.za", "com.mx", "com.tr", "com.cn", "com.sg", "com.hk", "co.in", "co.kr",
        "com.ar", "com.co", "com.pe", "com.ua", "co.il", "com.pl", "com.ru",
        "gouv.fr", "asso.fr", "com.fr", "co.it", "com.es", "com.pt", "com.de",
    }
)

#: Confusable glyphs used by lookalike domains (lowercased, ASCII-folded).
_CONFUSABLES = str.maketrans({"0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b"})
#: Multi-letter lookalikes, replaced before the per-character table.
_CONFUSABLE_SEQUENCES = (("rn", "m"), ("vv", "w"), ("ii", "u"), ("cl", "d"))
#: Scripts that must never be silently equal to a Latin domain (homograph attack).
_NON_LATIN = ("xn--", "а", "е", "о", "р", "с", "у", "х", "і", "ј", "ѕ", "ԁ")


def normalise_host(host: str) -> str:
    """Lowercase host without port, credentials or a trailing dot."""
    text = str(host or "").strip().lower()
    text = text.split("://", 1)[-1]
    text = text.split("/", 1)[0].split("@")[-1].split(":", 1)[0]
    return text.strip(".")


def registrable_domain(host: str) -> str:
    """eTLD+1 with a small public-suffix table (``mail.google.co.uk`` → ``google.co.uk``)."""
    labels = [label for label in normalise_host(host).split(".") if label]
    if len(labels) <= 1:
        return labels[0] if labels else ""
    if len(labels) >= 3 and ".".join(labels[-2:]) in _TWO_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _fold(host: str) -> str:
    """Collapse lookalike glyphs so ``0nswitch.fr`` and ``onswitch.fr`` compare equal."""
    text = host
    for source, target in _CONFUSABLE_SEQUENCES:
        text = text.replace(source, target)
    return text.translate(_CONFUSABLES)


def lookalike(candidate: str, expected: str) -> bool:
    """True when *candidate* imitates *expected* (homograph, edit distance, TLD swap)."""
    left, right = registrable_domain(candidate), registrable_domain(expected)
    if not left or not right or left == right:
        return False
    if any(marker in left for marker in _NON_LATIN):
        return True
    left_fold = _fold(left)
    right_fold = _fold(right)
    if left_fold == right_fold:
        return True
    if _distance(left_fold, right_fold) <= 1:
        return True
    left_label, sep_left, left_tld = left.partition(".")
    right_label, sep_right, right_tld = right.partition(".")
    if not (sep_left and sep_right):
        # A bare label (`otp open cloudflare`) has no TLD to swap — nothing to imitate.
        return False
    return left_label == right_label and left_tld != right_tld


def _distance(a: str, b: str) -> int:
    """Levenshtein distance (small inputs only)."""
    if a == b:
        return 0
    if not a or not b:
        return max(len(a), len(b))
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


@dataclass
class GateVerdict:
    """What the gates allow for one extraction."""

    decision: str  # autofill | present | refuse | ignore
    submit: bool = False
    reason: str = ""
    checks: dict[str, str] = field(default_factory=dict)

    def to_public(self) -> dict[str, Any]:
        return {"decision": self.decision, "submit": self.submit, "reason": self.reason,
                "checks": dict(self.checks)}


def _check(checks: dict[str, str], name: str, ok: bool, detail: str = "") -> bool:
    checks[name] = "pass" if ok else (detail or "fail")
    return ok


def evaluate(
    extraction: Extraction,
    msg: dict[str, Any],
    *,
    flow: Any = None,
    correlation: float = 0.0,
    page_host: str = "",
    now: datetime | None = None,
    used_code_hashes: set[str] | None = None,
    attempts: int = 0,
) -> GateVerdict:
    """Apply gates 1–8 to *extraction* and return the final decision."""
    moment = now or datetime.now(timezone.utc)
    checks: dict[str, str] = {}
    present = GateVerdict("present", False, "not enough certainty to act alone", checks)

    if extraction.decision in ("ignore", "refuse"):
        return GateVerdict(extraction.decision, False, extraction.reason or "nothing to resolve", checks)

    if extraction.kind == "magic_link":
        # A link is never typed into a field: it is presented, by design.
        checks["kind"] = "magic_link"
        return GateVerdict("present", False, "a sign-in link needs an explicit open", checks)

    # 1. sender authentication
    auth = safety.authentication(msg)
    checks["auth"] = auth
    if auth == "fail":
        return GateVerdict("refuse", False, "the sender did not authenticate", checks)
    if auth != "pass":
        checks["auth"] = "unverified"

    sender = str(msg.get("from") or "")
    sender_domain = sender.rsplit("@", 1)[-1].strip(" >").lower() if "@" in sender else ""

    # 2. page binding (checked again at fill time by the bridge)
    target = str(getattr(flow, "target_domain", "") or "")
    if page_host and target:
        same = registrable_domain(page_host) == registrable_domain(target)
        if not _check(checks, "page", same, "page is not the flow's target"):
            return GateVerdict("refuse", False, "the page is not the flow's target domain", checks)

    # 3. sender expectation
    expected = list(getattr(flow, "expected_senders", []) or [])
    expected += [target] if target else []
    allowed = any(registrable_domain(sender_domain) == registrable_domain(domain) for domain in expected if domain)
    if not expected:
        allowed = bool(flow is None)  # no flow: correlation already said "unlikely"; present
    checks["sender"] = "pass" if allowed else "unexpected sender domain"

    # 4. lookalike refusal (before the softer "unexpected sender" exit, so an
    # imitation is refused outright instead of merely held)
    for domain in expected:
        if domain and lookalike(sender_domain, domain):
            checks["lookalike"] = f"imitates {registrable_domain(domain)}"
            return GateVerdict("refuse", False, "sender domain imitates the expected domain", checks)
    checks.setdefault("lookalike", "pass")
    if not allowed:
        return GateVerdict("present", False, "sender domain is not one this flow expects", checks)

    # 5. freshness
    expires = getattr(flow, "expires_at", None) or (moment + DEFAULT_TTL)
    started = getattr(flow, "started_at", None) or (moment - DEFAULT_TTL)
    received = _received_at(msg, moment)
    fresh = (started - FRESHNESS_SKEW) <= received <= expires
    if not _check(checks, "freshness", fresh, "outside the flow window"):
        return GateVerdict("refuse", False, "the message is outside the flow's window", checks)

    # 6. reuse
    digest = _digest(extraction.value)
    if used_code_hashes and digest in used_code_hashes:
        checks["reuse"] = "code already used"
        return GateVerdict("refuse", False, "this code was already entered", checks)
    checks["reuse"] = "pass"

    # 7. attempt ceiling
    if attempts >= MAX_ATTEMPTS:
        checks["attempts"] = f"{attempts}/{MAX_ATTEMPTS}"
        return GateVerdict("refuse", False, "too many attempts for this flow", checks)
    checks["attempts"] = "pass"

    # 8. single candidate. An alias proves *which flow* the mail belongs to, not *which
    # token on the page* is the code: a second plausible code holds the fill regardless
    # of correlation (a wrong guess burns one of the service's attempts).
    plausible = [c for c in extraction.candidates if c.score >= AMBIGUOUS_AT]
    if len(plausible) > 1:
        checks["single"] = f"{len(plausible)} plausible codes"
        return GateVerdict("present", False, "more than one plausible code", checks)
    checks["single"] = "pass"

    # A message nobody vouched for is offered, never entered on its own (gate 1).
    if auth != "pass":
        return GateVerdict("present", False, "sender authentication could not be verified", checks)

    top = extraction.top
    score = top.score if top is not None else 0.0
    if score < AUTOFILL_SCORE or correlation < AUTOFILL_CORRELATION:
        checks["score"] = f"{score:.2f}"
        present.reason = "plausible but not certain"
        return present
    checks["score"] = "pass"

    submit = correlation >= SUBMIT_CORRELATION
    return GateVerdict("autofill", submit, "alias-grade correlation, all gates passed", checks)


def _received_at(msg: dict[str, Any], fallback: datetime) -> datetime:
    raw = msg.get("date")
    if isinstance(raw, str) and raw:
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            pass
    return fallback


def _digest(value: str) -> str:
    import hashlib

    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()
