"""Field-name synonyms — carried forward and extended from the legacy `credsearch` map.

The legacy map (server/database/schema.sql, `configuration` rows) was:

    username: user, login, usr, account, email_username, uname, handle, nick
    email:    email, mail, e-mail, email_address, e_mail, emailaddress
    password: password, pass, pwd, passwd, secret, passphrase, pin, hash

Two defects came with it and are fixed here:

1. **Substring matching.** `normalized.includes(pattern)` means the *username* pattern
   `user` matches the header `user_agent`, and `pass` matches `passport`. A header named
   `passport` therefore became a password column, and every passport number in the dump
   was fingerprinted as a secret. Matching here is on TOKENS (split on non-alphanumerics)
   and on whole normalized names, never on a substring.

2. **One bucket for hashes.** `hash` mapped to `password`, so a bcrypt column and a
   plaintext column were indistinguishable. `hash` maps to `password_hash` now, and the
   value is classified by its shape (see classify.detect_hash_format).

Russian headers are mapped too — a large corpus is largely CP1251 dumps with
`логин`/`пароль`/`почта` columns.
"""

from __future__ import annotations

import re

# Canonical field -> accepted header names (already lowercased, punctuation stripped).
FIELD_SYNONYMS: dict[str, frozenset[str]] = {
    "email": frozenset({
        "email", "mail", "emailaddress", "emailadress", "mailaddress", "e-mail",
        "почта", "элпочта", "адресэлектроннойпочты", "мейл",
    }),
    "username": frozenset({
        "username", "user", "login", "usr", "account", "uname", "handle", "nick",
        "nickname", "userid", "accountname", "screenname", "member",
        "логин", "пользователь", "ник", "аккаунт", "имяпользователя",
    }),
    "password": frozenset({
        "password", "pass", "pwd", "passwd", "secret", "passphrase", "pin", "passcode",
        "пароль", "пасворд", "коддоступа",
    }),
    "password_hash": frozenset({
        "hash", "passwordhash", "passhash", "pwhash", "hashedpassword", "hashed",
        "хэш", "хеш", "парольхэш",
    }),
    "domain": frozenset({
        "domain", "site", "website", "url", "host", "hostname", "origin", "sitename",
        "сайт", "домен", "хост", "адрес",
    }),
    "phone": frozenset({
        "phone", "tel", "telephone", "mobile", "cell", "phonenumber", "msisdn",
        "телефон", "мобильный", "номер",
    }),
    "name": frozenset({
        "name", "fullname", "firstname", "lastname", "surname", "fio", "фио", "имя",
        "фамилия", "отчество",
    }),
    "address": frozenset({
        "address", "addr", "street", "city", "zip", "postcode", "postalcode",
        "адрес", "город", "улица", "индекс",
    }),
    "dob": frozenset({"dob", "birthdate", "birthday", "dateofbirth", "др", "датарождения"}),
    "passport": frozenset({"passport", "passportno", "passportnumber", "паспорт"}),
    "national_id": frozenset({
        "nationalid", "ssn", "snils", "inn", "idnumber", "idcard", "личныйномер",
        "снилс", "инн", "паспортид",
    }),
    "tax_id": frozenset({"taxid", "vat", "vatid", "taxnumber", "tin", "налоговыйномер"}),
    "iban": frozenset({"iban", "accountnumber", "bankaccount", "bic", "swift", "счет", "бик"}),
    "card_bin": frozenset({"card", "cardnumber", "cc", "creditcard", "pan", "cardbin", "карта"}),
    "ip": frozenset({"ip", "ipaddress", "remoteip", "clientip", "ipадрес"}),
    "vin": frozenset({"vin", "vinnumber", "вин"}),
    "medical": frozenset({"diagnosis", "medical", "icd", "bloodtype", "диагноз"}),
    "employment": frozenset({"employment", "employer", "company", "position", "jobtitle",
                             "работодатель", "компания", "должность"}),
    "education": frozenset({"education", "school", "university", "degree", "образование"}),
    "social_profile": frozenset({
        "vk", "telegram", "instagram", "facebook", "twitter", "social", "profile",
        "соцсеть", "профиль",
    }),
    "url": frozenset({"link", "href", "uri", "сайтссылка"}),
    "source_name": frozenset({"source", "leak", "leakname", "database", "breach", "источник"}),
}

# Which canonical fields are actually secret. Everything else may appear in a report.
SECRET_FIELDS = frozenset({"password", "password_hash"})

_HEADER_SPLIT = re.compile(r"[^0-9a-zа-яё]+", re.IGNORECASE)

# Words that decorate a header without adding a second field: `passport number`,
# `e mail`, `address line 1`. Anything else (agent, count, type…), means the header is
# about something this map does not own.
_QUALIFIERS = frozenset({
    "e", "number", "no", "n", "id", "line", "field", "value", "val", "1", "2", "3",
    "col", "column", "str", "text",
})

# Reverse index, built once.
_BY_NAME: dict[str, str] = {
    name: canonical for canonical, names in FIELD_SYNONYMS.items() for name in names
}


def normalize_header(name: str) -> str:
    """Lowercase and strip all punctuation/whitespace: `E-Mail Address` -> `emailaddress`."""
    return _HEADER_SPLIT.sub("", (name or "").strip().lower())


def map_field(name: str) -> str | None:
    """Canonical field for a header, or None when it is not a known field.

    Whole-token match first (`user_agent` -> token `user` would be a false positive, so
    tokens are only used when the normalized whole name misses AND the name is short).
    """
    norm = normalize_header(name)
    if not norm:
        return None
    hit = _BY_NAME.get(norm)
    if hit:
        return hit
    # Decorated headers (`user_login`, `passport number`). The whole-name lookup above
    # already covers compounds whose punctuation was stripped, so this path only has to
    # handle a real header plus QUALIFIERS. Returning the first token that happens to
    # match is the legacy substring bug in another costume: `user_agent` became a
    # username column, and every user-agent string in the dump became a "username".
    tokens = [t for t in _HEADER_SPLIT.split((name or "").lower()) if t]
    if len(tokens) == 1:
        return _BY_NAME.get(tokens[0])
    matched = {_BY_NAME[t] for t in tokens if t in _BY_NAME}
    if len(matched) != 1:
        return None
    unmatched = [t for t in tokens if t not in _BY_NAME]
    if all(t in _QUALIFIERS for t in unmatched):
        return matched.pop()
    return None


def is_header_row(cells: list[str]) -> bool:
    """Does this row look like a header rather than data?

    Requires at least two cells to map to canonical fields and none of them to look like
    a value (an `@`, a long random token). One mapped cell is a coincidence.
    """
    if len(cells) < 2:
        return False
    mapped = 0
    for cell in cells:
        text = (cell or "").strip()
        if not text:
            continue
        if "@" in text or len(text) > 48:
            return False
        if map_field(text):
            mapped += 1
    return mapped >= 2
