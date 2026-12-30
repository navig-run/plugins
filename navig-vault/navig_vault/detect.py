"""Is this config value a secret? — the classifier behind ``vault adopt`` and ``vault doctor``.

Four levels, decided locally (nothing is sent anywhere):

* ``confirmed`` — the value has a known credential shape: an issuer prefix from
  :mod:`navig_vault.classify` (``sk-ant-``, ``ghp_``, ``sk_live_`` …) or a public
  token format (AWS ``AKIA…``, Slack ``xox?-``, GitLab ``glpat-``, npm, SendGrid,
  a PEM private key). The format list follows the high-precision rules of
  Gitleaks/TruffleHog; patterns are written here, not vendored.
* ``likely`` — the NAME says secret (``*_SECRET``, ``*_TOKEN``, ``*PASSWORD``,
  ``*_API_KEY`` …, not ``*_ID`` / ``*_URL`` / ``*_PATH`` …) and the value is a
  real 8+ character value, or the value is a URL with a password in it.
* ``possible`` — a short secret-named value, a secret-named value that reads like
  text (a UI label such as ``hidePassword: "Hide password"``), or a long
  high-entropy value under a neutral name. Never adopted unless asked for.
* ``ordinary`` — everything else, and every empty value, reference, placeholder,
  boolean or number.

A high-entropy value alone is never more than ``possible``: hashes, ids and
build digests look exactly like keys.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

__all__ = ["CONFIRMED", "LIKELY", "ORDINARY", "POSSIBLE", "Detection", "detect"]

CONFIRMED, LIKELY, POSSIBLE, ORDINARY = "confirmed", "likely", "possible", "ordinary"
RANK = {CONFIRMED: 3, LIKELY: 2, POSSIBLE: 1, ORDINARY: 0}

_EXTRA_FORMATS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^(AKIA|ASIA)[A-Z0-9]{16}$"), "AWS access key id"),
    (re.compile(r"^xox[abprs]-[A-Za-z0-9-]{10,}$"), "Slack token"),
    (re.compile(r"^glpat-[A-Za-z0-9_-]{20,}$"), "GitLab token"),
    (re.compile(r"^npm_[A-Za-z0-9]{36}$"), "npm token"),
    (re.compile(r"^SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}$"), "SendGrid key"),
    (re.compile(r"^shp(at|ss|ca|pa)_[a-fA-F0-9]{32}$"), "Shopify token"),
    (re.compile(r"^rk_(live|test)_[A-Za-z0-9]{20,}$"), "Stripe restricted key"),
    (re.compile(r"^whsec_[A-Za-z0-9]{20,}$"), "Stripe webhook secret"),
    (re.compile(r"-----BEGIN ([A-Z]+ )*PRIVATE KEY-----"), "private key"),
]

_SECRET_WORDS = {"SECRET", "SECRETS", "TOKEN", "TOKENS", "PASSWORD", "PASSWD", "PWD", "PASS",
                 "APIKEY", "PASSPHRASE", "CREDENTIAL", "CREDENTIALS", "PRIVATE", "SALT",
                 "DSN", "AUTH", "COOKIE", "SIGNATURE", "KEY"}
_TWO_WORDS = {("API", "KEY"), ("ACCESS", "KEY"), ("SECRET", "KEY"), ("PRIVATE", "KEY"),
              ("SIGNING", "KEY"), ("ENCRYPTION", "KEY"), ("MASTER", "KEY"), ("CLIENT", "SECRET")}
# A last name token that makes the variable metadata about a secret, not the secret.
_NOT_SECRET_TAIL = {"ID", "IDS", "URL", "URI", "HOST", "PORT", "PATH", "FILE", "DIR", "NAME", "USER",
                    "USERNAME", "EMAIL", "REGION", "ENDPOINT", "TTL", "EXPIRY", "EXPIRES", "TIMEOUT",
                    "LENGTH", "LEN", "SIZE", "ALGORITHM", "ALG", "HEADER", "TYPE", "MODE", "ENABLED",
                    "FORMAT", "PREFIX", "VERSION", "COUNT", "LIMIT", "SCOPE", "SCOPES"}
# ANON: a Supabase anon key is the public client key by design (it ships in the browser
# bundle and RLS guards the data), the same role as a Stripe publishable key.
_PUBLIC = {"PUBLIC", "PUBLISHABLE", "PK", "ANON"}

_PLACEHOLDER = re.compile(
    r"^(?:<[^>]*>|\[[^\]]*\]|x{3,}|\*{3,}|\.{3,}|-+|changeme|change[-_]me|replace[-_ ]?me|"
    r"your[-_ ].*|.*[-_]here|todo|tbd|none|null|nil|undefined|example|placeholder|dummy|"
    r"secret|password|token|test|sample|default|fixme)$",
    re.IGNORECASE,
)
# A placeholder written INTO a realistic-looking value: a template keeps the issuer prefix
# and says what to put there ("sk_test_...", "whsec_your_webhook_secret",
# "replace_with_a_long_random_string", "dev-change-me-now"). Measured 2026-12-20: these made
# up most of the plaintext findings on a real project, once per checked-out copy of a
# tracked .env.example. A word only counts between separators, so a random key that
# happens to contain the letters "your" is still read as a key.
_PLACEHOLDER_MARK = re.compile(
    r"(?:\.{3}|…|(?-i:x{4,}|X{4,})|(?:^|[-_ .])(?:your|replace|change|changeme|example|placeholder|"
    r"dummy|insert|fill|todo|fixme)(?:[-_ .]|$)|[-_](?:here|me)$)",
    re.IGNORECASE,
)
# A value that is wholly a template expression ("{{ $randomString() }}", "{% secret %}",
# "<%= ENV['KEY'] %>") is filled in at run time, the same as a ``${VAR}`` reference.
_TEMPLATE_EXPR = re.compile(r"^(?:\{\{.*\}\}|\{%.*%\}|<%=?.*%>)$", re.DOTALL)
_NUMBER = re.compile(r"^[+-]?\d+(\.\d+)?$")
_BOOL = {"true", "false", "yes", "no", "on", "off"}


@dataclass(frozen=True)
class Detection:
    level: str
    reason: str
    issuer: str = ""

    @property
    def is_secret(self) -> bool:
        return self.level in (CONFIRMED, LIKELY)


def _tokens(name: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.upper()) if t]


def secret_name(name: str) -> bool:
    toks = _tokens(name)
    if not toks or toks[-1] in _NOT_SECRET_TAIL or _PUBLIC & set(toks):
        return False
    if any((a, b) in _TWO_WORDS for a, b in zip(toks, toks[1:])):
        return True
    # A bare *_KEY is a secret only when nothing after it qualifies it (checked above);
    # "KEY" inside a longer name (PRIMARY_KEY_COLUMN) is not.
    if toks[-1] == "KEY":
        return len(toks) >= 2
    return any(t in _SECRET_WORDS - {"KEY"} for t in toks)


def _entropy(value: str) -> float:
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(value)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def _ordinary_value(value: str) -> bool:
    v = value.strip()
    if not v:
        return True
    if v.startswith("vault://") or "${VAULT:" in v or "${BLACKBOX:" in v or "${CRED:" in v:
        return True
    if v.startswith("${") and v.endswith("}"):
        return True  # a placeholder for another variable
    return bool(_PLACEHOLDER.match(v) or _NUMBER.match(v) or v.lower() in _BOOL)


def _placeholder_written_in(value: str) -> bool:
    """A template expression, or a placeholder marker inside a realistic-looking value.

    Checked only AFTER the known formats, so a real private-key block or token that happens
    to contain "..." is still caught. A URL is left to the password check."""
    v = value.strip()
    if _TEMPLATE_EXPR.match(v):
        return True
    # A sentence ("Paste your token here") is the text rule's call, not a placeholder.
    if "://" in v or any(ch.isspace() for ch in v):
        return False
    return bool(_PLACEHOLDER_MARK.search(v))


_LETTERS = "A-Za-z\u00C0-\u024F\u0370-\u03FF\u0400-\u04FF\u0590-\u06FF\u3040-\u30FF\u4E00-\u9FFF"
_WORD = re.compile(rf"[{_LETTERS}]+(?:[-'’][{_LETTERS}]+)*")
_PROSE_NUMBER = re.compile(r"\d+(?:[.,]\d+)?%?")
_INTERPOLATION = re.compile(r"\{\{?\s*[\w.]+\s*\}?\}|%[sd]|%\([\w]+\)s|\$\{?\w+\}?")
_EDGE_PUNCT = "\"'«»“”‘’()[]<>.,:;!?…*•·–—-/|"


def _reads_like_text(value: str) -> bool:
    """Prose, not a key: two or more letter-only words, and every other token a plain
    number, punctuation or a ``{{placeholder}}`` — a UI label such as "Hide password",
    "At least {{min}} characters" or "Name / email *". One token that mixes letters with
    digits or symbols (``hunter2``, ``p@ss``) makes it a credential again."""
    words = 0
    for raw in value.split():
        tok = raw.strip(_EDGE_PUNCT)
        if not tok or _PROSE_NUMBER.fullmatch(tok) or _INTERPOLATION.fullmatch(tok):
            continue
        if not _WORD.fullmatch(tok):
            return False
        words += 1
    return words >= 2


def _url_password(value: str) -> bool:
    if "://" not in value or "@" not in value:
        return False
    try:
        parts = urlsplit(value.strip())
        password = parts.password
    except ValueError:
        return False
    return bool(password) and not _ordinary_value(password) and not password.startswith("$")


def _known_format(value: str) -> str | None:
    v = value.strip()
    for rx, issuer in _EXTRA_FORMATS:
        if rx.search(v):
            return issuer
    if len(v) >= 16 and not any(ch.isspace() for ch in v):
        from .classify import _value_guess  # noqa: PLC0415

        guess = _value_guess(v)
        if guess is not None and guess.issuer not in ("Twilio account SID", "Twilio messaging service"):
            return guess.issuer
    return None


def detect(name: str, value: str) -> Detection:
    """Classify one ``name=value``. Reads the value in memory only; returns no part of it."""
    if value is None or _ordinary_value(value):
        return Detection(ORDINARY, "empty, a reference, a placeholder, a number or a flag")
    issuer = _known_format(value)
    if issuer:
        return Detection(CONFIRMED, f"{issuer} format", issuer)
    if _placeholder_written_in(value):
        return Detection(ORDINARY, "a placeholder or a template expression")
    if _url_password(value):
        return Detection(LIKELY, "a connection URL with an embedded password")
    v = value.strip()
    if secret_name(name):
        if _reads_like_text(v):
            # A UI label or a sentence ("Hide password", "Enter your token") under a
            # secret-sounding key — a locale file is full of them. A passphrase can look
            # the same, so it stays visible (``possible``) but is never counted as secret.
            return Detection(POSSIBLE, "the name marks a secret, but the value reads like text")
        if len(v) >= 8:
            return Detection(LIKELY, "the name marks a secret")
        return Detection(POSSIBLE, "the name marks a secret, but the value is very short")
    toks = _tokens(name)
    named_metadata = bool(toks) and (toks[-1] in _NOT_SECRET_TAIL or bool(_PUBLIC & set(toks)))
    if (not named_metadata and len(v) >= 24 and not any(ch.isspace() for ch in v)
            and "/" not in v.strip("/")):
        if _entropy(v) >= 4.0:
            return Detection(POSSIBLE, "a long high-entropy value")
    return Detection(ORDINARY, "ordinary configuration value")
