"""A security mail as the event it reports: what happened, to which account, from where.

"Security alert: 1 message(s)" plus the first lines of the mail made the reader open it to
learn that someone signed in to TikTok. The facts are in the mail, so they are read here and
shown as a notification::

    🔐 TikTok: new sign-in · @handle
    📱 iPhone · 📍 Occitanie · 🕒 24.12 10:57
    If this was you, there is nothing to do. If not, change your password now.

Known layouts are read by pattern, without AI. For the others :mod:`navig_email.learn` may have
added ``item["learned"]``, whose facts are the email's own words. A fact that is not found is
left out, never guessed. The mail may be forged, so nothing it links to is ever
offered: the "Not me" button opens an address from the fixed list below.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from navig_email.messages import display_name, domain_of

#: Sender domain -> (service name, its own security page or ""). Never taken from a mail.
SERVICES: dict[str, tuple[str, str]] = {
    "tiktok.com": ("TikTok", "https://www.tiktok.com/setting"),
    "google.com": ("Google", "https://myaccount.google.com/device-activity"),
    "github.com": ("GitHub", "https://github.com/settings/sessions"),
    "cloudflare.com": ("Cloudflare", "https://dash.cloudflare.com/profile/sessions"),
    "accountprotection.microsoft.com": ("Microsoft", "https://account.live.com/Activity"),
    "facebookmail.com": ("Facebook", "https://accountscenter.facebook.com/password_and_security"),
    "mail.instagram.com": ("Instagram", "https://accountscenter.instagram.com/password_and_security"),
    "paypal.com": ("PayPal", "https://www.paypal.com/myaccount/security"),
}

#: What happened, most specific first. The subject is read before the body.
_KINDS: tuple[tuple[str, str], ...] = (
    ("app_password", r"app password|mot de passe d.application|парол\w* приложени"),
    ("two_factor", r"(?:2|two)[- ]step verification|(?:two[- ]factor(?: authentication)?|2fa) (?:(?:was|has been|is) (?:now )?)?"
                   r"(?:turned|enabled|disabled|removed|added|changed)"),
    ("recovery", r"recovery (?:email|phone)"),
    ("password", r"password (?:was |has been )?(?:created|removed|changed|reset)|"
                 r"mot de passe (?:a (?:bien )?[ée]t[ée] )?(?:modifi|chang[ée]|r[ée]initialis[ée])|"
                 r"парол\w* (?:был )?(?:успешно )?(?:измен[её]н|сброшен)"),
    ("signin", r"new (?:sign|log)[- ]?in|sign(?:ed)?[- ]?in (?:on|to|from)|log[- ]?in from|"
               r"nouvelle connexion|новый вход|новий вхід|neue anmeldung|(?:nuevo )?inicio de sesi[oó]n|nuovo accesso|"
               r"nov[oa] (?:login|acesso|in[ií]cio de sess[aã]o)|nowe logowanie|nieuwe (?:aanmelding|login)|"
               r"[úu]j bejelentkez[ée]s|yeni (?:giriş|oturum)|新しい(?:ログイン|サインイン)|新(?:的)?登[录入錄]"),
    ("suspicious", r"suspicious|unusual activity|activit[ée] suspecte|подозрительн|verd[äa]chtig|sospechos|sospett|suspeit"),
)

#: "Password reset" names both a finished change and a request that changed nothing yet.
_RESET_ASKED = re.compile(r"password reset (?:request|link|instruction)|request\w* (?:to reset|(?:a |your )?password reset)"
                          r"|has not (?:been )?changed|hasn['’]t (?:been )?changed", re.I)
_CHANGE_DONE = re.compile(r"password (?:was|has been) (?:created|removed|changed|reset)|"
                          r"mot de passe (?:a (?:bien )?[ée]t[ée] )?(?:modifi|chang[ée]|r[ée]initialis[ée])|"
                          r"парол\w* (?:был )?(?:успешно )?(?:измен[её]н|сброшен)", re.I)
#: A subject that offers a reset. The recovery lane also holds two-step changes and address
#: confirmations, so the lane itself says nothing about the password.
_RESET_OFFERED = re.compile(r"reset (?:your |my )?password|forgot(?:ten)? (?:your |my )?password|"
                            r"recover (?:your |my )?account|account recovery(?! (?:email|phone))|"
                            r"mot de passe oubli[ée]|r[ée]initialis\w*.{0,20}mot de passe|"
                            r"(?:сброс\w*|восстановлени\w*) (?:парол|доступ|аккаунт)", re.I)

_LABEL_END = r"(?=\s+(?:-\s*)?(?:[A-ZÀ-ÝА-Я][\w'’ ]{1,22}\s?:\s|(?:If|Si|Если|Not)\b)|\s-\s|$)"
_DEVICE = re.compile(r"\b(?:type d['’]appareil|appareil|device(?: type)?|устройство)\s?:\s*(.{2,60}?)" + _LABEL_END, re.I)
_DEVICE_INLINE = re.compile(r"\bsign-?in (?:on|from) (?:an? )?(?:new )?([A-Z][\w. ]{1,30}?)(?=\s+\S+@|\s+We\b|[.,]|$)")
_BROWSER = re.compile(r"\bbrowser\s?:\s*(Mozilla/\S+ .{0,220})", re.I)
_PLACE = re.compile(r"\b(?:lieu|location|место)\s?:\s*(.{2,60}?)" + _LABEL_END, re.I)
_PLACE_INLINE = re.compile(r"\bIP address near ([^.\d]{2,60}?)(?=\s+If\b|[.]|$)")
_HANDLE = re.compile(r"(?<![\w.])@([A-Za-z0-9_.]{2,30})\b")
_ISOLATES = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


@lru_cache(maxsize=8)
def _strings(language: str) -> dict[str, str]:
    path = Path(__file__).parent / "locales" / f"{language}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def language() -> str:
    """The operator's language code."""
    try:
        from navig.core.i18n import current_language

        return str(current_language() or "en")
    except Exception:  # noqa: BLE001 — standalone install, or no language set
        return "en"


def language_name() -> str:
    """The same, as the AI is told it."""
    code = language()
    return {"en": "English", "fr": "French", "ru": "Russian", "de": "German", "es": "Spanish",
            "it": "Italian", "pl": "Polish", "hu": "Hungarian", "ja": "Japanese",
            "zh-Hans": "Simplified Chinese"}.get(code, code)


def t(key: str, **fields: Any) -> str:
    """One string in the operator's language; English when it has no translation."""
    try:
        text = _strings(language()).get(key)
    except (OSError, ValueError):
        text = None
    return (text or _strings("en")[key]).format(**fields)


def _flat(text: Any) -> str:
    bare = re.sub(r"<[^>]+>|https?://\S+", " ", _ISOLATES.sub("", str(text or "")))
    return re.sub(r"\s+", " ", bare).strip()


def site_of(domain: str) -> str:
    """``authentification.impots.gouv.fr`` -> ``impots.gouv.fr``."""
    parts = domain.split(".")
    keep = 3 if len(parts) > 2 and parts[-2] in ("gouv", "gov", "gob", "co", "com", "org", "net", "ac") else 2
    return ".".join(parts[-keep:])


def service_of(sender: str) -> tuple[str, str]:
    """``(name, security page)``. An unlisted sender is named by its domain as well."""
    domain = domain_of(sender).lower()
    for known, found in SERVICES.items():
        if domain == known or domain.endswith("." + known):
            return found
    name = display_name(sender)
    if "@" in name:  # no name written: the site says more than a bare address
        return site_of(domain) or name, ""
    if domain and domain not in name:
        name = f"{name} ({domain})"
    return name or "?", ""


def when(value: Any) -> str:
    """The mail's time on this machine's clock. It used to be printed in UTC."""
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if at.tzinfo is not None:
        at = at.astimezone()
    return f"{at:%d.%m %H:%M}"


def _device(body: str) -> str:
    match = _DEVICE.search(body) or _DEVICE_INLINE.search(body)
    if match:
        # "iPhone19,7" is a part number, not a name.
        return re.sub(r"^(iPhone|iPad|Mac\w*)\d+,\d+$", r"\1", match.group(1).strip(" .-"))
    agent = _BROWSER.search(body)
    if not agent:
        return ""
    text = agent.group(1)
    browser = next((n for mark, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"),
                                      ("Chrome/", "Chrome"), ("Safari/", "Safari")) if mark in text), "")
    system = next((n for mark, n in (("Windows", "Windows"), ("iPhone", "iPhone"), ("Android", "Android"),
                                     ("Mac OS", "macOS"), ("Linux", "Linux")) if mark in text), "")
    return ", ".join(part for part in (browser, system) if part)


def read(item: dict[str, Any]) -> dict[str, str]:
    """The event in one mail. Every value is plain text, ``""`` when the mail does not say."""
    subject, body = _flat(item.get("subject")), _flat(item.get("body") or item.get("snippet"))
    service, page = service_of(str(item.get("from") or ""))
    kind = next(
        (name for text in (subject, body[:400]) for name, pattern in _KINDS if re.search(pattern, text, re.I)),
        "other",
    )
    if _RESET_OFFERED.search(subject) and not _CHANGE_DONE.search(subject):
        finished = _CHANGE_DONE.search(body[:400]) and not _RESET_ASKED.search(body[:400])
        kind = "password" if finished else "reset"
    elif kind == "password" and _RESET_ASKED.search(f"{subject}\n{body[:400]}") and not _CHANGE_DONE.search(subject):
        kind = "reset"
    handle = _HANDLE.search(body[:400])
    place = _PLACE.search(body) or _PLACE_INLINE.search(body)
    learned = {fact["type"]: fact["value"] for fact in (item.get("learned") or {}).get("facts") or []}
    return {
        "kind": kind, "service": service, "page": page, "subject": subject,
        "account": f"@{handle.group(1).rstrip('.')}" if handle else learned.get("account", ""),
        "device": _device(body) or learned.get("device", ""),
        "place": (place.group(1).strip(" .-") if place else "") or learned.get("place", ""),
        "when": when(item.get("date")),
    }


def render_learned(item: dict[str, Any]) -> str:
    """An ordinary automatic mail as its event (Telegram HTML): what happened, then the facts."""
    from navig_email._compat import escape_html as esc
    from navig_email.learn import CATEGORIES, FACTS

    found = item["learned"]
    values = {fact["type"]: fact["value"] for fact in found["facts"]}
    facts = [f"{icon} {values[kind]}" for kind, icon in FACTS.items() if kind in values]
    if received := when(item.get("date")):
        facts.append(f"🕒 {received}")
    source = " · ".join(str(p) for p in (item.get("mailbox"), item.get("identity_label") or item.get("identity")) if p)
    lines = [f"{CATEGORIES[found['category']]} <b>{esc(service_of(str(item.get('from') or ''))[0])}: "
             f"{esc(found['headline'])}</b>", esc(" · ".join(facts))]
    if source:
        lines.append(f"<i>✉️ {esc(source)}</i>")
    return "\n".join(line for line in lines if line)


def render(item: dict[str, Any]) -> str:
    """The notification text (Telegram HTML)."""
    from navig_email._compat import escape_html as esc
    from navig_email.notice import _redact
    from navig_email.priority import _code_of

    ev = read(item)
    # An unrecognised alert shows its subject, which can carry a code: never in full.
    ev["subject"] = (item.get("learned") or {}).get("headline") or _redact(ev["subject"], _code_of(item))
    account = f" · {ev['account']}" if ev["account"] else ""
    head = t(ev["kind"], service=ev["service"], account=account, subject=ev["subject"][:140])
    facts = " · ".join(
        f"{icon} {ev[key]}" for icon, key in (("📱", "device"), ("📍", "place"), ("🕒", "when")) if ev[key]
    )
    copies = int(item.get("copies") or 1)
    source = " · ".join(
        str(part) for part in (
            item.get("mailbox"), item.get("identity_label") or item.get("identity"),
            t("copies", n=copies) if copies > 1 else "",
        ) if part
    )
    lines = [f"🔐 <b>{esc(head)}</b>", esc(facts), esc(t("advice_reset" if ev["kind"] == "reset" else "advice"))]
    if source:
        lines.append(f"<i>✉️ {esc(source)}</i>")
    return "\n".join(line for line in lines if line)
