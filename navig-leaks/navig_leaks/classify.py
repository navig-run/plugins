"""Classification: what kind of leak is this, what data does it carry, how sure are we.

CONFIDENCE IS A SUM OF NAMED EVIDENCE, NOT A VIBE
-------------------------------------------------
Each signal contributes a bounded amount and is recorded in `evidence` on the source
row. The legacy extractor did the same arithmetic but never recorded which signals
fired, so a 0.6 could not be audited or improved. Here the cap is explicit and the
signals are inspectable (`navig leaks sources show <id>`).

The hash detector is the part that decides whether a value is a *secret to fingerprint*
or a *hash to compare*. Getting it wrong in either direction produces a false negative,
which for an exposure tool is the failure that matters.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import fields
from .normalize import normalize_domain

_BCRYPT = re.compile(r"^\$2[abxy]?\$\d{2}\$[./A-Za-z0-9]{53}$")
_ARGON2 = re.compile(r"^\$argon2(?:id|i|d)\$")
_PHPASS = re.compile(r"^\$P\$[./A-Za-z0-9]{31}$")
_SSHA = re.compile(r"^\{SSHA\}")
_MYSQL = re.compile(r"^\*[0-9A-F]{40}$")
_SHA_CRYPT = re.compile(r"^\$[56]\$[./A-Za-z0-9]{8,}\$[./A-Za-z0-9]{43,86}$")
_HEX = re.compile(r"^[0-9a-fA-F]+$")

# Hex length -> algorithm. 32 hex is MD5 or NTLM; MD5 is the overwhelming prior for a
# leaked dump, so NTLM is offered only as an alternative label, never as the default.
_HEX_LENGTHS: dict[int, tuple[str, float]] = {
    32: ("md5", 0.9),
    40: ("sha1", 0.9),
    64: ("sha256", 0.9),
    128: ("sha512", 0.85),
}

_CYRILLIC = re.compile(r"[\u0400-\u04FF]")

# Filename tokens that name an infostealer family or a distribution channel.
_VENDOR_TOKENS = {
    "redline": "RedLine", "racoon": "Raccoon", "vidar": "Vidar", "lumma": "Lumma",
    "agenttesla": "Agent Tesla", "tesla": "Agent Tesla", "meta": "MetaStealer",
    "stealc": "StealC", "r00t": "R00t", "private": "Private",
}
# Filename/region → ISO-3166-1 alpha-2 (or a region code). Breach dumps name their
# country in the file more reliably than their content does: `belarus.7z`,
# `italy base 2024.rar`, `.south_africa.7z`. This is the separation key.
COUNTRY_NAMES: dict[str, tuple[str, str]] = {
    "australia": ("AU", "Australia"), "austria": ("AT", "Austria"),
    "belarus": ("BY", "Belarus"), "belgium": ("BE", "Belgium"),
    "brazil": ("BR", "Brazil"), "bulgaria": ("BG", "Bulgaria"),
    "canada": ("CA", "Canada"), "china": ("CN", "China"),
    "croatia": ("HR", "Croatia"), "cyprus": ("CY", "Cyprus"),
    "czech": ("CZ", "Czechia"), "denmark": ("DK", "Denmark"),
    "estonia": ("EE", "Estonia"), "finland": ("FI", "Finland"),
    "france": ("FR", "France"), "germany": ("DE", "Germany"),
    "greece": ("GR", "Greece"), "hungary": ("HU", "Hungary"),
    "india": ("IN", "India"), "indonesia": ("ID", "Indonesia"),
    "ireland": ("IE", "Ireland"), "israel": ("IL", "Israel"),
    "italy": ("IT", "Italy"), "japan": ("JP", "Japan"),
    "kazakhstan": ("KZ", "Kazakhstan"), "kyrgyzstan": ("KG", "Kyrgyzstan"),
    "latvia": ("LV", "Latvia"), "lithuania": ("LT", "Lithuania"),
    "luxembourg": ("LU", "Luxembourg"), "malta": ("MT", "Malta"),
    "mexico": ("MX", "Mexico"), "moldova": ("MD", "Moldova"),
    "netherlands": ("NL", "Netherlands"), "newzealand": ("NZ", "New Zealand"),
    "norway": ("NO", "Norway"), "pakistan": ("PK", "Pakistan"),
    "poland": ("PL", "Poland"), "portugal": ("PT", "Portugal"),
    "romania": ("RO", "Romania"), "russia": ("RU", "Russia"),
    "serbia": ("RS", "Serbia"), "singapore": ("SG", "Singapore"),
    "slovakia": ("SK", "Slovakia"), "slovenia": ("SI", "Slovenia"),
    "southafrica": ("ZA", "South Africa"), "spain": ("ES", "Spain"),
    "sweden": ("SE", "Sweden"), "switzerland": ("CH", "Switzerland"),
    "turkey": ("TR", "Turkey"), "ukraine": ("UA", "Ukraine"),
    "unitedkingdom": ("GB", "United Kingdom"), "uk": ("GB", "United Kingdom"),
    "usa": ("US", "United States"), "unitedstates": ("US", "United States"),
    "uzbekistan": ("UZ", "Uzbekistan"), "vietnam": ("VN", "Vietnam"),
    # Regions that appear as files but are not single countries.
    "europe": ("EU", "Europe (region)"), "asia": ("AS", "Asia (region)"),
    "africa": ("AF", "Africa (region)"), "latam": ("LA", "Latin America (region)"),
}

_COUNTRY_SCAN = re.compile(r"[^a-z]+")

# Filenames are often `users.Morocco`, `.south_africa`, `italy base 2024`; the separators
# therefore have to be treated as part of the token, not as word boundaries.
_CHANNEL_TOKENS = ("telegram", "t.me", "tg", "discord", "pastebin", "raidforums",
                   "breachforums", "exploit.in", "xss.is", "nulled")


@dataclass(slots=True)
class SourceClassification:
    leak_type: str = "unknown"
    source_category: str = "unknown"
    country_hint: str | None = None
    country_label: str | None = None
    language: str | None = None
    vendor: str | None = None
    date_leaked: str | None = None
    provenance: str | None = None
    confidence: float = 0.0
    evidence: list[str] = field(default_factory=list)

    def as_row(self) -> dict[str, object]:
        return {
            "leak_type": self.leak_type,
            "source_category": self.source_category,
            "country_hint": self.country_hint,
        "country_label": self.country_label,
            "language": self.language,
            "vendor": self.vendor,
            "date_leaked": self.date_leaked,
            "provenance": self.provenance,
            "classification_confidence": round(self.confidence, 3),
        }


# ── hashes ─────────────────────────────────────────────────────────────────


def detect_hash_format(value: str | None) -> tuple[str | None, float]:
    """Return (algorithm, confidence). Confidence 0 means "not a hash"."""
    if not value:
        return None, 0.0
    text = value.strip()
    if len(text) < 16 or len(text) > 256 or " " in text:
        return None, 0.0
    if _BCRYPT.match(text):
        return "bcrypt", 1.0
    if _ARGON2.match(text):
        return "argon2", 1.0
    if _PHPASS.match(text):
        return "phpass", 0.95
    if _SSHA.match(text):
        return "ssha", 0.95
    if _MYSQL.match(text):
        return "mysql_native", 0.95
    if _SHA_CRYPT.match(text):
        return "sha_crypt", 0.95
    if _HEX.match(text):
        entry = _HEX_LENGTHS.get(len(text))
        if entry:
            return entry
        if len(text) == 16:
            return "mysql_old", 0.6
    return None, 0.0


# ── per-row data classes ───────────────────────────────────────────────────


_ATTR_CLASS_MAP: dict[str, str] = {
    "email": "email",
    "username": "username",
    "password": "password",
    "password_hash": "password_hash",
    "phone": "phone",
    "name": "name",
    "address": "address",
    "dob": "dob",
    "passport": "passport",
    "national_id": "national_id",
    "tax_id": "tax_id",
    "iban": "iban",
    "card_bin": "card_bin",
    "ip": "ip",
    "vin": "vin",
    "medical": "medical",
    "employment": "employment",
    "education": "education",
    "social_profile": "social_profile",
    "url": "url",
}


def data_classes(email: str | None, username: str | None, password: str | None,
                 password_hash: str | None, domain: str | None,
                 attrs: dict[str, str] | None = None) -> list[str]:
    """The data classes this single observed record carries. Sorted, deduplicated."""
    found: set[str] = set()
    if email:
        found.add("email")
    if username:
        found.add("username")
    if password:
        found.add("password")
    if password_hash:
        found.add("password_hash")
    if domain:
        found.add("url")
    for key in (attrs or {}):
        mapped = _ATTR_CLASS_MAP.get(key)
        if mapped:
            found.add(mapped)
        elif key.startswith("field:"):
            label = key.split(":", 1)[1].lower()
            for canonical, data_class in _ATTR_CLASS_MAP.items():
                if canonical in label or label in canonical:
                    found.add(data_class)
                    break
    return sorted(found)


# ── source-level classification ────────────────────────────────────────────


def classify_source(
    *,
    filename: str = "",
    path_hint: str = "",
    detected_format: str = "unknown",
    sample_text: str = "",
    rules: list[dict[str, object]] | None = None,
    has_header: bool = False,
) -> SourceClassification:
    """Combine format, filename evidence and script statistics."""
    result = SourceClassification()
    label = f"{path_hint}/{filename}".lower()

    evidence: list[str] = []
    score = 0.0

    # 1. Format is the strongest single signal.
    by_format = {
        "sql": ("sql_dump", "database", 0.5),
        "jsonl": ("mixed", "unknown", 0.25),
        "stealer_log": ("stealer_log", "stealer", 0.55),
        "hash_list": ("hash_dump", "unknown", 0.45),
        "email_list": ("email_list", "unknown", 0.4),
        "colon_pairs": ("combolist", "unknown", 0.35),
        "csv": ("mixed", "unknown", 0.15),
        "tsv": ("mixed", "unknown", 0.15),
        "kv": ("config_dump", "unknown", 0.3),
        "unknown": ("unknown", "unknown", 0.0),
    }
    leak_type, category, base = by_format.get(detected_format, ("unknown", "unknown", 0.0))
    if base:
        score += base
        evidence.append(f"format is {detected_format} (+{base:.2f})")

    # 2. Filename/path rules (legacy templates, now with recorded evidence).
    for rule in rules or []:
        pattern = str(rule.get("pattern") or "")
        if not pattern:
            continue
        try:
            m = re.search(pattern, label)
        except re.error:
            continue
        if not m:
            continue
        weight = min(0.25, 0.1 + int(rule.get("priority", 0)) / 1000)
        score += weight
        evidence.append(f"path matches rule '{rule.get('name')}' (+{weight:.2f})")
        if rule.get("leak_type"):
            leak_type = str(rule["leak_type"])
        if rule.get("source_category"):
            category = str(rule["source_category"])
        extraction = rule.get("extraction_rules")
        if isinstance(extraction, str) and "$date" in extraction and not result.date_leaked:
            groups = {k: v for k, v in m.groupdict().items() if v}
            if groups.get("date"):
                result.date_leaked = _normalize_date(groups["date"])

    # 3. Date in path (names the leak date, not an observation date).
    if not result.date_leaked:
        for candidate in re.findall(r"(?:19|20)\d{2}[-_.](?:0?[1-9]|1[0-2])", label):
            result.date_leaked = _normalize_date(candidate)
            score += 0.05
            evidence.append(f"path carries a date ({candidate})")
            break

    # 3b. Country: the filename names it more reliably than the content does.
    country = infer_country(f"{path_hint}/{filename}")
    if country:
        result.country_hint, result.country_label = country
        score += 0.08
        evidence.append(f"path names {result.country_label} ({result.country_hint}) (+0.08)")

    # 4. A header row is DECLARED evidence: the file says what its columns are.
    if has_header and sample_text:
        header_line = sample_text.splitlines()[0] if sample_text.splitlines() else ""
        cells = [cell.strip() for cell in header_line.replace("	", ",").split(",")]
        mapped = {fields.map_field(cell) for cell in cells if cell}
        mapped.discard(None)
        if {"email", "password"} <= mapped or {"username", "password"} <= mapped:
            leak_type = "combolist" if "email" in mapped else "account_dump"
            score += 0.2
            evidence.append(f"header declares {sorted(m for m in mapped if m)} (+0.20)")
        elif "email" in mapped and "password_hash" in mapped:
            leak_type = "hash_dump"
            score += 0.2
            evidence.append("header declares an email and a hash column (+0.20)")
        elif "email" in mapped:
            if leak_type == "unknown":
                leak_type = "email_list"
            score += 0.1
            evidence.append("header declares an email column (+0.10)")

    # 5. Script statistics from the sample.
    if sample_text:
        cyrillic = len(_CYRILLIC.findall(sample_text))
        latin = sum(1 for ch in sample_text[:50000] if ch.isascii() and ch.isalpha())
        if cyrillic >= 10 and cyrillic > latin:
            result.language = "ru"
            result.country_hint = "RU"
            score += 0.1
            evidence.append(f"{cyrillic} Cyrillic characters in the sample")

    # 6. Vendor / channel.
    for token, vendor in _VENDOR_TOKENS.items():
        if token in label.replace("-", "").replace("_", ""):
            result.vendor = vendor
            score += 0.05
            evidence.append(f"path names the {vendor} stealer family")
            break
    for channel in _CHANNEL_TOKENS:
        if channel in label:
            result.source_category = _channel_category(channel)
            result.provenance = channel
            score += 0.05
            evidence.append(f"path names the distribution channel '{channel}'")
            break

    # 7. A domain in the filename is provenance, not a leak type.
    if not result.provenance:
        stem = re.sub(r"\.(zip|rar|7z|gz|tar|txt|csv|tsv|jsonl|sql|001)$", "", filename, flags=re.I)
        for token in re.split(r"[^A-Za-z0-9.\-]+", stem):
            parsed = normalize_domain(token)
            if parsed and len(parsed[0].split(".")) >= 2 and not parsed[0].endswith(".txt"):
                result.provenance = parsed[0]
                break

    result.leak_type = leak_type
    result.source_category = category
    result.confidence = min(score, 1.0)
    result.evidence = evidence
    return result


def infer_country(text: str) -> tuple[str, str] | None:
    """Return (ISO code, label) for the first country name found in the path.

    Longest name first, so `southafrica` wins over a stray `africa`, and `unitedkingdom`
    over `uk` appearing inside another word.
    """
    if not text:
        return None
    folded = re.sub(r"[^a-z]+", "", text.lower())
    for name in sorted(COUNTRY_NAMES, key=len, reverse=True):
        if len(name) < 3:
            continue
        if name in folded:
            return COUNTRY_NAMES[name]
    for word in re.findall(r"(?<![a-z])(uk|usa|uae)(?![a-z])", text.lower()):
        if word in COUNTRY_NAMES:
            return COUNTRY_NAMES[word]
    return None


def country_label(code: str | None) -> str:
    if not code:
        return "—"
    for _name, (iso, label) in COUNTRY_NAMES.items():
        if iso == code:
            return label
    return code


def _channel_category(channel: str) -> str:
    if channel in {"telegram", "t.me", "tg", "discord"}:
        return "chat_apps"
    if channel in {"pastebin"}:
        return "paste"
    if channel in {"raidforums", "breachforums", "exploit.in", "xss.is", "nulled"}:
        return "forum"
    return "unknown"


def _normalize_date(raw: str) -> str:
    text = raw.replace("_", "-").replace(".", "-")
    return text


# ── severity ───────────────────────────────────────────────────────────────


_SEVERITY_ORDER = ("critical", "high", "medium", "low", "info")

# Data classes that make an exposure materially worse, and by how much.
_CLASS_WEIGHT = {
    "password": 40, "password_hash": 20, "iban": 25, "card_bin": 25,
    "passport": 30, "national_id": 30, "tax_id": 25, "medical": 30,
    "dob": 10, "phone": 10, "address": 15, "name": 10,
    "email": 10, "username": 5, "ip": 5, "vin": 10, "employment": 5,
}


def severity_for(record_count: int, classes: list[str], source_count: int = 1) -> str:
    """Deterministic severity from counts — no opinion, arithmetic."""
    score = 0
    for data_class in classes:
        score += _CLASS_WEIGHT.get(data_class, 2)
    if record_count >= 1_000_000:
        score += 30
    elif record_count >= 100_000:
        score += 20
    elif record_count >= 1_000:
        score += 10
    elif record_count >= 10:
        score += 5
    if source_count >= 5:
        score += 15
    elif source_count >= 2:
        score += 8

    if score >= 70:
        return "critical"
    if score >= 45:
        return "high"
    if score >= 20:
        return "medium"
    if score >= 5:
        return "low"
    return "info"


def worst_severity(values: list[str]) -> str:
    for level in _SEVERITY_ORDER:
        if level in values:
            return level
    return "info"
