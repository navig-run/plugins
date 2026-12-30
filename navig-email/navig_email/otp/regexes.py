"""Code shapes and language anchors for one-time codes in email.

Pure lexing and scoring vocabulary: no I/O, no model, no mailbox. The extractor
(:mod:`navig_email.otp.extractor`) turns these signals into a decision; the gates
(:mod:`navig_email.otp.gates`) can still refuse it.

Why not one regex: a code is a *token in context*, not a pattern. "842913 is your
verification code" and "Order 842913 shipped" are byte-identical in shape. Shape +
anchor + negative context + position is the smallest thing that separates them, and
the structural signals (isolated line, subject match, prominent block) carry more
weight than the token itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: Narrow enough to avoid matching through words, wide enough for hyphenated codes.
#: Sentence punctuation (``.``, ``:``, ``!``) is a boundary, not part of the token: an OTP
#: line usually ends in a full stop.
_TOKEN = re.compile(r"(?<![\w@-])([A-Za-z0-9][A-Za-z0-9-]{2,13})(?![\w@-])")

#: A four-letter run means a word/brand, not a mixed-case code ("o2switch", "abc123").
_LETTER_RUN = re.compile(r"[A-Za-z]{4,}")

#: Code shapes, best first. A shape only counts when the token carries a digit.
_SHAPES: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("hyphenated", re.compile(r"[A-Z0-9]{2,5}(?:-[A-Z0-9]{2,5}){1,2}"), 0.50),
    ("digits", re.compile(r"\d{4,10}"), 0.55),
    ("alnum", re.compile(r"[A-Z0-9]{6,10}"), 0.45),
    ("mixed", re.compile(r"[A-Za-z0-9]{6,8}"), 0.40),
)

#: Anchor words, per language. Stemmed where a language inflects.
ANCHORS: dict[str, tuple[str, ...]] = {
    "en": (
        "verification code", "security code", "one-time", "one time", "otp", "passcode",
        "verify", "verification", "confirm your", "sign in code", "login code", "2fa",
        "two-factor", "authentication code", "access code", "your code",
    ),
    "fr": (
        "code de vérification", "code de securite", "code de sécurité", "code à usage unique",
        "code unique", "vérification", "verification", "confirmer", "connexion", "double authentification",
        "code d'accès", "votre code",
    ),
    "de": (
        "bestätigungscode", "sicherheitscode", "einmalcode", "einmalpasswort", "verifizierung",
        "anmeldung", "dein code", "ihr code", "zugangscode",
    ),
    "es": (
        "código de verificación", "codigo de verificacion", "código de seguridad", "código único",
        "verificación", "iniciar sesión", "tu código", "código de acceso",
    ),
    "it": ("codice di verifica", "codice di sicurezza", "codice monouso", "accesso", "il tuo codice"),
    "pt": ("código de verificação", "codigo de verificacao", "código de segurança", "seu código"),
    "nl": ("verificatiecode", "beveiligingscode", "eenmalige code", "inlogcode"),
    "ru": (
        "код подтверждения", "код проверки", "одноразовый код", "код безопасности",
        "ваш код", "вход", "авторизация",
    ),
}

#: Every anchor, longest first so "code de vérification" wins over "code".
_ALL_ANCHORS: tuple[str, ...] = tuple(
    sorted({a for words in ANCHORS.values() for a in words}, key=len, reverse=True)
)

#: Words that make a nearby number NOT a code.
_NEGATIVE_WORDS = re.compile(
    r"\b(?:order|commande|bestellung|pedido|заказ|invoice|facture|rechnung|factura|счёт|счет|"
    r"receipt|reçu|quittung|ticket|tracking|suivi|sendung|seguimiento|"
    r"unsubscribe|désabonner|abmelden|отписаться|promo|discount|remise|rabatt|скидк|"
    r"code client|identifiant client|siret|siren|rcs|tva|capital social|"
    r"numéro de client|support technique|case id|incident)\b",
    re.IGNORECASE,
)
_CURRENCY = re.compile(r"[€$£¥₽]\s*$|^\s*[€$£¥₽]|(?:€|\$|£|¥|₽)\s?\d|\d\s?(?:€|\$|£|¥|₽)")
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_PHONE_HINT = re.compile(r"(?:\+\d{1,3}[\s.-]?|\(\d{2,4}\)[\s.-]?|\b\d{2,4}[\s.-]\d{2,4}[\s.-]\d{2,4}\b)")
_URL = re.compile(r"https?://[^\s<>\"')\]]+")

#: Paths that mark a URL as an authentication link rather than marketing.
#: ``auth`` must not match an AUTHOR page: a newsletter byline links ``/author/<name>``,
#: and on 2026-12-11 that alone made a Deep View issue arrive as "One-time code".
#: ``authorize`` / ``authorization`` (OAuth) still count.
_MAGIC_LINK_HINT = re.compile(
    r"(?:verify|verification|confirm|confirmer|auth(?!ors?(?![a-z]))|magic|token|activate|reset|validate|"
    r"bestaetigen|bestätigen|codigo|código)",
    re.IGNORECASE,
)
_MAGIC_LINK_NOISE = re.compile(
    r"(?:unsubscribe|désabonner|abmelden|privacy|terms|conditions|preferences|profile|/help|mailto:)",
    re.IGNORECASE,
)

_FOOTER_WORDS = re.compile(r"\b(?:unsubscribe|désabonner|abmelden|copyright|©|all rights reserved)\b", re.IGNORECASE)


@dataclass
class Candidate:
    """One code-shaped token found in a message."""

    value: str
    shape: str
    start: int
    end: int
    score: float = 0.0
    evidence: list[str] = field(default_factory=list)

    @property
    def masked(self) -> str:
        """Display form: last four characters, everything before masked."""
        return mask_code(self.value)


def mask_code(value: str) -> str:
    """``842913`` → ``••2913``; short codes keep only their tail."""
    text = str(value or "")
    if len(text) <= 2:
        return "•" * len(text)
    keep = 4 if len(text) > 4 else 2
    return "•" * (len(text) - keep) + text[-keep:]


def classify(token: str) -> tuple[str, float] | None:
    """``(shape, base_score)`` for a code-shaped token, else ``None``."""
    if not token or not any(ch.isdigit() for ch in token):
        return None
    for name, pattern, base in _SHAPES:
        if not pattern.fullmatch(token):
            continue
        if name == "mixed":
            # A code is uniformly cased and is not a word: "o2switch" and "abc123" differ
            # by a four-letter run, and brand names are the commonest false positive seen
            # on real mail.
            if not (token.isupper() or token.islower()):
                continue
            if _LETTER_RUN.search(token):
                continue
            return name, base
        return name, base
    return None


def tokenise(text: str) -> list[tuple[str, int, int]]:
    """Every candidate token with its offsets, in reading order."""
    return [(m.group(1), m.start(1), m.end(1)) for m in _TOKEN.finditer(text or "")]


def anchor_hit(window: str) -> str | None:
    """The first authentication anchor in *window* (language-agnostic)."""
    low = window.lower()
    for anchor in _ALL_ANCHORS:
        if anchor in low:
            return anchor
    return None


def languages(text: str) -> list[str]:
    """Languages with an anchor in *text* (best-effort, order of confidence)."""
    low = (text or "").lower()
    hits = [lang for lang, words in ANCHORS.items() if any(w in low for w in words)]
    return hits


def negative_signals(window: str) -> list[str]:
    """Contexts that disqualify a nearby token from being a code."""
    out: list[str] = []
    if _NEGATIVE_WORDS.search(window):
        out.append("order-or-account-word")
    if _CURRENCY.search(window):
        out.append("currency")
    if _PHONE_HINT.search(window):
        out.append("phone-like")
    return out


def is_year(token: str) -> bool:
    return bool(_YEAR.fullmatch(token))


def neighbour_digits(text: str, start: int, end: int) -> bool:
    """True when the token is one group of a longer, separated number on the same line."""
    before = text[max(0, start - 2) : start]
    after = text[end : end + 2]
    if "\n" in before or "\n" in after:
        return False  # a line break ends the number: a repeat on the next line is its own token
    return bool(re.search(r"\d[ .-]$", before)) or bool(re.match(r"^[ .-]\d", after))


def in_footer(text: str, end: int) -> bool:
    """True when the token sits in the bottom fifth of the body."""
    return bool(text) and end > int(len(text) * 0.8) and bool(_FOOTER_WORDS.search(text[end:]))


def mask_urls(text: str) -> str:
    """Replace URLs with spaces, keeping offsets — a token inside a link is a link param."""
    return _URL.sub(lambda m: " " * (m.end() - m.start()), text or "")


def find_magic_links(text: str) -> list[str]:
    """Authentication-shaped URLs, best first (marketing and unsubscribe links dropped)."""
    scored: list[tuple[int, str]] = []
    seen: set[str] = set()
    for match in _URL.finditer(text or ""):
        url = match.group(0).rstrip(".,);")
        if url in seen or _MAGIC_LINK_NOISE.search(url):
            continue
        seen.add(url)
        score = 0
        if _MAGIC_LINK_HINT.search(url):
            score += 2
        if len(url) > 120 or "?" in url:
            score += 1
        scored.append((score, url))
    return [url for score, url in sorted(scored, key=lambda p: p[0], reverse=True) if score >= 2]


_EXPIRY = re.compile(
    r"(?:expire[sd]?|valable?|gültig|válido|истекает|действует)\D{0,20}?(\d{1,3})\s*"
    r"(minute|min|hour|heure|stunde|hora|час|minuten?)",
    re.IGNORECASE,
)


def expiry_minutes(text: str) -> int | None:
    """Minutes an explicit "expires in N minutes" promises, if the mail says so."""
    match = _EXPIRY.search(text or "")
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    return amount * 60 if unit.startswith(("hour", "heure", "stunde", "hora", "час")) else amount


#: Subjects of security notices from the provider itself (sign-in, app password, recovery address).
SECURITY_SUBJECT = re.compile(
    r"(?:security alert|app password|new sign[- ]?in|new log[- ]?in|log[- ]?in from|"
    r"signed in to your account|nouvelle connexion|новый вход|"
    r"password (?:was )?(?:created|removed|changed|reset)|recovery email|"
    r"suspicious|unusual activity|2-step verification|two-step verification|"
    r"alerte de s[ée]curit[ée]|activit[ée] suspecte|оповещение (?:системы )?безопасности|подозрительн|новий вхід|"
    r"neue anmeldung|sicherheits(?:warnung|hinweis)|verd[äa]chtige|"
    r"nuevo inicio de sesi[oó]n|alerta de segur(?:idad|an[çc]a)|actividad sospechosa|atividade suspeita|"
    r"nuovo accesso|avviso di sicurezza|nov[oa] (?:login|acesso|in[ií]cio de sess[aã]o)|"
    r"nowe logowanie|alert bezpiecze[ńn]stwa|nieuwe aanmelding|[úu]j bejelentkez[ée]s|biztons[áa]gi (?:figyelmeztet|riaszt)|"
    r"yeni (?:giriş|oturum)|新しい(?:ログイン|サインイン)|セキュリティ通知|新(?:的)?登[录入錄]|安全(?:提醒|警报))",
    re.IGNORECASE,
)
