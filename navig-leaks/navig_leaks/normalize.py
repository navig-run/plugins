"""Normalization — the difference between "found" and "not found".

`Alice@Example.COM `, `alice@example.com` and `alice@example.com.` are one identity and
must produce one fingerprint, or a real exposure reads as a miss. A password is the
opposite: `Passw0rd` and `passw0rd` are different secrets, so the password path here
does NO case folding, NO trimming, NO unicode normalization — it only encodes.

Normalization is deliberately conservative. Over-normalizing (stripping dots from the
local part of a Gmail address, say) invents identities the corpus never contained.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata

# A pragmatic address matcher. RFC 5322 in a regex is a famous trap; the corpus is
# machine-generated data, not mail headers, so a bounded structural match is right.
_EMAIL_RE = re.compile(r"^[^\s@<>()\[\],;:\"\\]{1,64}@[^\s@<>()\[\],;:\"\\]{1,255}\.[A-Za-z]{2,63}$")
_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_TLD_RE = re.compile(r"\.([a-z]{2,63})$")
_PHONE_RE = re.compile(r"^\+?[0-9][0-9 ()\-.]{6,20}[0-9]$")
_URL_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

# Characters that indicate a value is a NAME (person), not an identity handle.
_PERSON_HINTS = (" ", "-", "'")

# What a handle is allowed to contain. Anything else (`{"broken`, `<tag>`, `a|b`) is
# structural noise from a malformed line, not an account name — and promoting it to an
# identity is how a junk file manufactures records.
_HANDLE_RE = re.compile(r"^[\w.$@+\-Ѐ-ӿ]{1,128}$", re.UNICODE)

_MAX_IDENTITY_LEN = 320


def clean(value: str | None) -> str:
    """Trim, drop BOM/zero-width characters, collapse internal whitespace."""
    if not value:
        return ""
    text = value.replace("\ufeff", "").replace("\u200b", "").replace("\x00", "")
    return _WS_RE.sub(" ", text).strip()


def normalize_email(value: str | None) -> str | None:
    text = clean(value).strip(".,;:<>()[]\"'")
    if not text or len(text) > _MAX_IDENTITY_LEN or text.count("@") != 1:
        return None
    local, _, domain = text.partition("@")
    if not local or not domain:
        return None
    domain_ascii = _idna(domain.lower())
    if domain_ascii is None:
        return None
    candidate = f"{local.lower()}@{domain_ascii}"
    if not _EMAIL_RE.match(candidate):
        # `user@host` with no dot is a local account, not an email address.
        if "@" in candidate and "." not in domain_ascii:
            return None
        return None
    return candidate


def normalize_username(value: str | None) -> str | None:
    text = clean(value).strip(".,;:<>()[]\"'")
    if not text:
        return None
    # `DOMAIN\user` (AD) and `user@DOMAIN` (UPN) both name the same account, so the
    # domain prefix comes off BEFORE the character check — otherwise every AD account
    # name in a dump is rejected for containing a backslash.
    if "\\" in text:
        text = text.rsplit("\\", 1)[-1]
    # MySQL backslash-escaped dumps (``O\'Brien``) and leaked quoting.
    text = text.replace("\\'", "'").replace('\\"', '"')
    if not text or len(text) > 128:
        return None
    # A handle never contains whitespace. Without this, a line of prose becomes an
    # "identity": `just some prose about nothing` was accepted as a username, which is
    # how a junk file inflates the corpus and how a later lookup returns a false hit.
    if any(ch.isspace() for ch in text):
        return None
    if not _HANDLE_RE.match(text):
        return None
    if not any(ch.isalnum() for ch in text):
        return None
    return text.lower()


def normalize_domain(value: str | None) -> tuple[str, str | None] | None:
    """Return (ascii_domain, tld). Strips scheme, userinfo, port, www., and path."""
    text = clean(value).lower()
    if not text:
        return None
    if _URL_SCHEME_RE.match(text):
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    text = text.rsplit("@", 1)[-1]
    if ":" in text and not text.startswith("["):
        text = text.split(":", 1)[0]
    text = text.strip(".")
    if text.startswith("www."):
        text = text[4:]
    ascii_domain = _idna(text)
    if ascii_domain is None or not _DOMAIN_RE.match(ascii_domain):
        return None
    m = _TLD_RE.search(ascii_domain)
    return ascii_domain, (m.group(1) if m else None)


def normalize_phone(value: str | None) -> str | None:
    text = clean(value)
    if not text or not _PHONE_RE.match(text):
        return None
    digits = re.sub(r"\D", "", text)
    if not 7 <= len(digits) <= 15:
        return None
    return ("+" if text.strip().startswith("+") else "") + digits


def is_email(value: str | None) -> bool:
    return normalize_email(value) is not None


def is_domain(value: str | None) -> bool:
    return normalize_domain(value) is not None


def is_ip(value: str | None) -> bool:
    try:
        ipaddress.ip_address(clean(value))
        return True
    except ValueError:
        return False


def split_identity(value: str | None) -> tuple[str, str] | None:
    """Classify a value that could be an email, username or phone.

    Returns (kind, normalized) or None. Order matters: an email is also a legal
    username, so it is tested first.
    """
    text = clean(value)
    if not text:
        return None
    email = normalize_email(text)
    if email:
        return ("email", email)
    if is_ip(text):
        return ("other", text.lower())
    phone = normalize_phone(text)
    if phone and sum(ch.isdigit() for ch in text) >= 7:
        return ("phone", phone)
    username = normalize_username(text)
    if username:
        return ("username", username)
    return None


def password_bytes(value: str) -> bytes:
    """Byte-exact. The ONLY correct conversion for a password."""
    return value.encode("utf-8", "surrogatepass")


def password_length_class(value: str) -> int:
    return len(value)


def person_likelihood(value: str) -> float:
    """0..1 — how much a value looks like a human name rather than a handle."""
    text = clean(value)
    if not text:
        return 0.0
    if "@" in text:
        return 0.0
    score = 0.0
    if any(h in text for h in _PERSON_HINTS):
        score += 0.5
    if text[0].isupper() and text[1:].islower():
        score += 0.2
    if len(text.split()) >= 2:
        score += 0.3
    return min(score, 1.0)


def strip_accents(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _idna(domain: str) -> str | None:
    """ASCII form for an internationalized domain; the raw form when IDNA rejects it."""
    if not domain:
        return None
    if domain.isascii():
        return domain
    try:
        return domain.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        return domain.lower()
