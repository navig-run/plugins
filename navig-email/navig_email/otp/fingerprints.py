"""Per-sender template fingerprints — the cheap, near-perfect first extraction layer.

A template is the little that repeats across one sender's authentication mail: the
code shape, the subject family, and (once learned) the anchor that sat next to the
code. Matching one turns "a 6-digit string in a big mail" into "this sender's code"
with the false-positive risk of a lookup table.

The store is a JSON file in the space (``mailroom/otp/templates.json``), versioned and
append-only in spirit: a learned template never overwrites a shipped one — it bumps
``support`` and keeps its own ``version`` so drift is visible instead of silent.

This module has **no I/O at import time** and never touches the network.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable


SCHEMA_VERSION = 1


@dataclass
class Template:
    """What one sender's authentication mail keeps repeating."""

    sender_domain: str
    shape: str = "digits"  # a code shape from regexes._SHAPES
    subject_hint: str = ""  # regex, matched against the decoded subject
    anchor: str = ""  # the context word seen next to the code
    support: int = 1
    precision: float = 1.0
    version: int = 1
    source: str = "seed"  # seed | learned
    learned_at: str = ""

    def matches_subject(self, subject: str) -> bool:
        if not self.subject_hint:
            return False
        try:
            return bool(re.search(self.subject_hint, subject or "", re.IGNORECASE))
        except re.error:  # a hand-edited template must not take the pipeline down
            return False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Template":
        known = {f: data[f] for f in cls.__dataclass_fields__ if f in data}  # type: ignore[attr-defined]
        return cls(**known)


#: The head of the distribution, shipped so a fresh install resolves the biggest
#: senders on message one. Shape only — no addresses, no subjects, no content.
SEED: tuple[Template, ...] = tuple(
    Template(sender_domain=d, shape=s, subject_hint=h, anchor=a, source="seed")
    for d, s, h, a in (
        ("google.com", "digits", r"(?:verification|security)\s+code|code\s+de\s+v[ée]rification", "code"),
        ("gmail.com", "digits", r"(?:verification|security)\s+code|code\s+de\s+v[ée]rification", "code"),
        ("microsoft.com", "digits", r"(?:verification|security)\s+code|code\s+de\s+s[ée]curit[ée]", "code"),
        ("live.com", "digits", r"(?:verification|security)\s+code", "code"),
        ("outlook.com", "digits", r"(?:verification|security)\s+code", "code"),
        ("apple.com", "digits", r"(?:verification|security)\s+code|code\s+de\s+v[ée]rification", "code"),
        ("icloud.com", "digits", r"(?:verification|security)\s+code", "code"),
        ("github.com", "digits", r"verification code|one-time code|sign in", "code"),
        ("gitlab.com", "digits", r"verification code|sign in code", "code"),
        ("stripe.com", "digits", r"verification|sign in", "code"),
        ("facebook.com", "digits", r"security code|verification code|code de s[ée]curit[ée]", "code"),
        ("instagram.com", "digits", r"security code|verification code", "code"),
        ("x.com", "digits", r"confirmation code|verification code", "code"),
        ("twitter.com", "digits", r"confirmation code|verification code", "code"),
        ("linkedin.com", "digits", r"code|verification", "code"),
        ("amazon.com", "digits", r"one[- ]time password|otp|verification code", "password"),
        ("amazon.fr", "digits", r"mot de passe à usage unique|code de vérification", "code"),
        ("paypal.com", "digits", r"security code|code de s[ée]curit[ée]|verification code", "code"),
        ("discord.com", "digits", r"verification code|login code|code", "code"),
        ("cloudflare.com", "digits", r"verification code|one-time code", "code"),
        ("openai.com", "digits", r"verification code|code", "code"),
        ("anthropic.com", "digits", r"verification code|code", "code"),
        ("slack.com", "digits", r"confirmation code|sign-in code|code", "code"),
        ("dropbox.com", "digits", r"security code|verification code", "code"),
        ("notion.so", "digits", r"code|verification", "code"),
        ("zoho.com", "digits", r"verification code|one-time password", "code"),
        ("zoho.eu", "digits", r"verification code|one-time password", "code"),
        ("yandex.ru", "digits", r"код|подтверждени", "код"),
        ("yandex.com", "digits", r"code|код", "code"),
        ("mail.ru", "digits", r"код|подтверждени", "код"),
        ("proton.me", "digits", r"verification code|code", "code"),
        ("fastmail.com", "digits", r"code|verification", "code"),
        ("o2switch.fr", "digits", r"code|double authentification|v[ée]rification", "code"),
        ("shopify.com", "digits", r"verification code|login code", "code"),
        ("coinbase.com", "digits", r"verification code|security code", "code"),
        ("binance.com", "digits", r"verification code|security code", "code"),
        ("wise.com", "digits", r"verification code|security code", "code"),
        ("revolut.com", "digits", r"verification code|security code", "code"),
    )
)


@dataclass
class TemplateStore:
    """Load/match/learn templates, persisted as one JSON document."""

    templates: dict[str, Template] = field(default_factory=dict)

    @classmethod
    def with_seeds(cls) -> "TemplateStore":
        return cls(templates={t.sender_domain: t for t in SEED})

    @classmethod
    def load(cls, data: Any) -> "TemplateStore":
        """A store from a JSON document; shipped seeds always fill the gaps."""
        store = cls.with_seeds()
        if not isinstance(data, dict):
            return store
        raw = data.get("templates")
        if not isinstance(raw, dict):
            return store
        for domain, payload in raw.items():
            if not isinstance(payload, dict):
                continue
            try:
                template = Template.from_dict(payload)
            except TypeError:
                continue
            if template.sender_domain:
                store.templates[template.sender_domain.lower()] = template
        return store

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "templates": {k: v.to_dict() for k, v in sorted(self.templates.items())},
        }

    def save(self, path: Any) -> None:
        """Persist to the space's ``mailroom/otp/templates.json`` (atomic write)."""
        from pathlib import Path

        from navig_sdk.files import atomic_write_json

        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.to_dict(), target)

    def learned(self) -> list[Template]:
        """Only the templates this install learned (seeds excluded)."""
        return [t for t in self.templates.values() if t.source != "seed"]

    def match(self, sender_domain: str, subject: str) -> Template | None:
        """The template for *sender_domain*, when the subject fits its family."""
        domain = (sender_domain or "").lower()
        if not domain:
            return None
        template = self.templates.get(domain)
        if template is None:
            # A subdomain of a known sender (mail.google.com, e.accountprotection…).
            for known, candidate in self.templates.items():
                if domain.endswith("." + known):
                    template = candidate
                    break
        if template is None:
            return None
        return template if template.matches_subject(subject) else None

    def learn(self, *, sender_domain: str, shape: str, subject: str, anchor: str = "") -> Template:
        """Record a confirmed extraction; a learned template never shadows a seed silently."""
        return self.learn_family(
            sender_domain=sender_domain,
            shape=shape,
            subject_family=subject_family(subject),
            anchor=anchor,
        )

    def learn_family(
        self,
        *,
        sender_domain: str,
        shape: str,
        subject_family: str,
        anchor: str = "",
    ) -> Template:
        """Learn from an already-normalized subject family (the form the registry stages)."""
        domain = (sender_domain or "").lower()
        hint = subject_family or ""
        existing = self.templates.get(domain)
        if existing is not None and existing.shape == shape and existing.source != "seed":
            existing.support += 1
            existing.precision = min(1.0, existing.precision + 0.02)
            existing.anchor = anchor or existing.anchor
            return existing
        if existing is not None and existing.source == "seed":
            existing.support += 1
            existing.anchor = anchor or existing.anchor
            return existing
        template = Template(
            sender_domain=domain,
            shape=shape,
            subject_hint=hint,
            anchor=anchor,
            source="learned",
            learned_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        self.templates[domain] = template
        return template

    def domains(self) -> Iterable[str]:
        return self.templates.keys()


def subject_family(subject: str) -> str:
    """A conservative subject regex from one observed subject (digits and names dropped)."""
    text = re.sub(r"\b\d{3,}\b", "", subject or "").strip()
    text = re.sub(r"\s+", " ", text)[:80]
    if not text:
        return ""
    # Keep the first few words as an alternation-free prefix match.
    words = [re.escape(w) for w in text.split(" ")[:4] if w]
    return "(?i)" + r"\s+".join(words)

