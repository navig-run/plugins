"""An email that asks for something, as the thing to do and its deadline.

"Rappel : Votre déclaration accessible en ligne" plus the first lines of the mail left the reader
to work out that a turnover declaration for November is due on the 31st. Both are written in the
mail, so they are read here, by pattern and without AI::

    📌 URSSAF: declare your turnover for November 2026
    ⏰ Due 31.12.2026 23:59
    «vous avez l'obligation de déclarer pour Novembre 2026 votre chiffre d'affaires…»

The headline is in the operator's language; the quote is the email's own words. A date counts as a
deadline only next to a word that says so, and one that could be read two ways (04/05 in English)
is left out rather than guessed. Codes and security mail never reach this module's callers.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any

from navig_email.event import _flat, service_of, t, when
from navig_email.messages import domain_of

#: Sender domain -> (name, its own site). A fixed list: a link in the mail is never offered.
PORTALS: dict[str, tuple[str, str]] = {
    "urssaf.fr": ("URSSAF", "https://www.autoentrepreneur.urssaf.fr/"),
    "impots.gouv.fr": ("Impôts", "https://www.impots.gouv.fr/"),
    "dgfip.finances.gouv.fr": ("Impôts", "https://www.impots.gouv.fr/"),
    "ameli.fr": ("Ameli", "https://www.ameli.fr/"),
    "caf.fr": ("CAF", "https://www.caf.fr/"),
    "francetravail.fr": ("France Travail", "https://www.francetravail.fr/"),
}

#: The reader is asked or obliged to do something.
_REQUEST = re.compile(
    r"\bvous (?:avez l['’]obligation|devez|[êe]tes (?:tenu|invit|pri)\w*)|\bnous vous (?:invitons|demandons|prions)"
    r"|\b(?:merci|pri[èe]re) de (?:bien |vouloir |nous |me |vous )*(?!ne\b)\w+(?:er|ir|re)\b|\bveuillez\b|\bil (?:vous )?(?:faut|reste à)\b"
    r"|\byou (?:must|need to|have to|are required to|should)\b|\b(?:please|kindly) (?!do not|don['’]t|ignore|note)\w+"
    r"|\baction required\b|\b(?:payment|invoice) is (?:over)?due\b"
    r"|\bвам (?:необходимо|нужно|следует)\b|\bвы (?:должны|обязаны)\b|\b(?:просим|необходимо|требуется)\b"
    r"|\bsie m[üu]ssen\b|\bbitte (?!nicht)\w+|\b(?:debe|tiene que)\b|\bpor favor\b|\bè necessario\b|\bla preghiamo\b",
    re.I,
)

#: What is asked, most specific first.
_KINDS: tuple[tuple[str, str], ...] = (
    ("turnover", r"\bd[ée]clar\w+\b.{0,60}\bchiffre d['’]affaires"),
    ("declare", r"\bd[ée]clar(?:er|ation)\b|\b(?:file|submit) (?:your|the) (?:tax )?(?:return|declaration)"
                r"|\b(?:подать|подайте|сдать) (?:налогов\w+ )?деклараци|\bsteuererkl[äa]rung"),
    ("pay", r"\b(?:payer|r[ée]gler)\b|\bpay\b(?! attention)|\bpayment is (?:over)?due"
            r"|\b(?:оплатить|оплатите|внести (?:платеж|платёж|оплату))\b|\b(?:bezahlen|überweisen|pagar)\b"),
    ("sign", r"\bsigner\b|\bsign (?:the|your|this)\b|\bподпи(?:сать|шите)\b|\bunterschreiben\b"),
    ("renew", r"\brenouveler\b|\brenew\b|\bпродлит[ьe]\b|\bverl[äa]ngern\b"),
    ("send", r"\b(?:envoyer|transmettre|fournir|joindre) (?:\w+ ){0,3}(?:documents?|pi[èe]ces?|justificatifs?)"
             r"|\b(?:send|provide|upload) (?:\w+ ){0,3}documents?|\b(?:прислать|предоставить|загрузить) (?:\w+ ){0,3}документ"),
)

_MONTHS = {name: number for number, names in enumerate((
    "janvier january jan январь января januar enero", "février fevrier february feb февраль февраля februar febrero",
    "mars march mar март марта märz marzo", "avril april apr апрель апреля abril",
    "mai may май мая mayo", "juin june jun июнь июня juni junio", "juillet july jul июль июля juli julio",
    "août aout august aug август августа agosto", "septembre september sep sept сентябрь сентября septiembre",
    "octobre october oct октябрь октября oktober octubre", "novembre november nov ноябрь ноября noviembre",
    "décembre decembre december dec декабрь декабря dezember diciembre"), 1) for name in names.split()}
_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))

_CUE = (r"(?:avant(?: le)?|au plus tard(?: le)?|jusqu['’]au|d['’]ici(?: le| au)?|date limite|[ée]ch[ée]ance"
        r"|before|by|until|no later than|deadline|due(?: date| on| by)?"
        r"|до|не позднее|срок|bis(?: zum)?|sp[äa]testens|antes del?|hasta el|entro il)")
_CLOCK = r"(?:[ ,]*(?:à|at|в|um|a las)?\s*(?P<h>[01]?\d|2[0-3])\s?[:hH]\s?(?P<m>[0-5]\d)\b)?"
_DATES = tuple(re.compile(rf"\b{_CUE}\b\W{{0,3}}(?:[^\W\d]{{1,10}}\W{{1,2}}){{0,2}}{shape}{_CLOCK}", re.I) for shape in (
    r"(?P<y>20\d\d)-(?P<mo>\d\d)-(?P<d>\d\d)\b",
    r"(?P<d>\d{1,2})(?P<sep>[/.])(?P<mo>\d{1,2})[/.](?P<y>20\d\d|\d\d)\b",
    rf"(?P<d>\d{{1,2}})(?:er|st|nd|rd|th|\.)?\s+(?:de\s+|of\s+)?(?P<name>{_MONTH})\b\.?(?:\s+(?:de\s+)?(?P<y>20\d\d))?",
    rf"(?P<name>{_MONTH})\b\.?\s+(?P<d>\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(?P<y>20\d\d))?",
))
#: "Nothing to pay before the 15th" names a date and asks for nothing.
_NOTHING = re.compile(r"\brien à\b|\bn['’](?:avez|est) pas\b|\binutile\b|\bno need\b|\bnothing to\b|\b(?:do not|don['’]t) (?:have|need) to\b"
                      r"|\bне (?:нужно|требуется|надо)\b|\bнет необходимости\b", re.I)
#: Words that name a deadline by themselves, without a request in the same sentence.
_DEADLINE = re.compile(r"date limite|au plus tard|[ée]ch[ée]ance|deadline|due (?:date|on|by)|no later than|не позднее|\bсрок\b"
                       r"|sp[äa]testens", re.I)
_PERIOD = re.compile(rf"\b(?:pour|du mois d[e'’]|au titre d[e'’]|for|за|für)\s*(?:le mois d[e'’]\s*)?(?P<name>{_MONTH})\s+(?P<y>20\d\d)\b", re.I)
#: The mail says it is automatic even when its headers do not.
_SELF_SENT = re.compile(
    r"ne (?:devez )?pas r[ée]pondre|g[ée]n[ée]r[ée] automatiquement|envoi automatique|do not reply|don['’]t reply"
    r"|automatically generated|automated (?:message|email)|не отвечайте|(?:создано|отправлено|сформировано) автоматически"
    r"|automatisch (?:erstellt|generiert|versendet)|no responda", re.I)
_ENGLISH = re.compile(r"\b(?:the|your|you|please)\b", re.I)


def automatic(text: str) -> bool:
    """Whether the mail's own text says a machine sent it."""
    return bool(_SELF_SENT.search(text))


def service(sender: str) -> tuple[str, str]:
    """``(name, its own site or "")`` for a sender address."""
    domain = domain_of(sender).lower()
    for known, found in PORTALS.items():
        if domain == known or domain.endswith("." + known):
            return found
    return service_of(sender)[0], ""


def _received(item: dict[str, Any]) -> date:
    try:
        return datetime.fromisoformat(str(item.get("date") or "").replace("Z", "+00:00")).date()
    except ValueError:
        return date.today()


def _sentences(text: str) -> list[str]:
    return [part for part in re.split(r"(?<=[.!?])\s+", text) if part]


def _asks(sentence: str) -> bool:
    return bool(_REQUEST.search(sentence)) and not _NOTHING.search(sentence)


def _due(text: str, received: date, *, english: bool) -> tuple[str, str]:
    """``("2026-12-31", "23:59")`` of the first deadline in *text*, ``("", "")`` when there is none."""
    found = sorted((m for shape in _DATES for m in shape.finditer(text)), key=lambda m: m.start())
    for match in found:
        part = match.groupdict()
        day = int(part["d"])
        month = _MONTHS[part["name"].lower()] if part.get("name") else int(part["mo"])
        if part.get("sep") == "/" and day != month and english:
            if day <= 12 and month <= 12:
                continue  # 04/05: April or May, nobody can tell
            if month > 12:
                day, month = month, day
        year = int(part["y"]) if part.get("y") else 0
        try:
            if year:
                due = date(year + 2000 if year < 100 else year, month, day)
            else:  # no year written: the next such day after the mail arrived
                due = date(received.year, month, day)
                if due < received - timedelta(days=60):
                    due = date(received.year + 1, month, day)
        except ValueError:
            continue
        clock = f"{int(part['h']):02d}:{part['m']}" if part.get("h") else ""
        return due.isoformat(), clock
    return "", ""


def _quote(sentence: str) -> str:
    """*sentence* without its greeting, at most 220 characters, cut between words."""
    sentence = re.sub(r"^[^,]{0,40},\s+(?=[A-ZÀ-ÝА-Я])", "", sentence).strip(" ,.")
    if len(sentence) > 220:
        sentence = sentence[:220].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return sentence


def read(item: dict[str, Any]) -> dict[str, str] | None:
    """What this email asks for; ``None`` when it asks for nothing that can be named.

    A promotion ("buy before the 31st") is not a task. A request with neither a known action nor a
    deadline is an ordinary email.
    """
    if "CATEGORY_PROMOTIONS" in (item.get("labels") or []) or item.get("promotion"):
        return None
    subject, body = _flat(item.get("subject")), _flat(item.get("body") or item.get("snippet"))[:6000]
    text = f"{subject}. {body}"
    sentences = _sentences(text)
    requests = [sentence for sentence in sentences if _asks(sentence)]
    if not requests:
        return None
    kind, asked = next(((name, sentence) for sentence in requests for name, pattern in _KINDS
                        if re.search(pattern, sentence, re.I)), ("other", ""))
    # A date elsewhere in the mail (opening hours, a contract's end) is not this request's deadline.
    due = clock = ""
    for sentence in sentences:
        if _asks(sentence) or (_DEADLINE.search(sentence) and not _NOTHING.search(sentence)):
            due, clock = _due(sentence, _received(item), english=bool(_ENGLISH.search(text)))
            if due:
                asked = asked or sentence
                break
    if not due and kind in ("other", "pay"):
        return None
    period = _PERIOD.search(text)
    return {
        "kind": kind, "due": due, "time": clock, "quote": _quote(asked),
        "period": f"{period['y']}-{_MONTHS[period['name'].lower()]:02d}" if period else "",
    }


def headline(item: dict[str, Any], found: dict[str, str]) -> str:
    """One line in the operator's language: who asks, and for what."""
    name = service(str(item.get("from") or ""))[0]
    if found["kind"] == "other":
        learned = (item.get("learned") or {}).get("headline")
        return f"{name}: {learned or _flat(item.get('subject'))[:140]}"
    period = ""
    if found["period"]:
        year, month = found["period"].split("-")
        period = t("ask_period", month=t("months").split()[int(month) - 1], year=year)
    return t(f"ask_{found['kind']}", service=name, period=period)


def due_text(found: dict[str, str]) -> str:
    """``31.12.2026 23:59``, or ``""``."""
    return f"{date.fromisoformat(found['due']):%d.%m.%Y} {found['time']}".strip() if found["due"] else ""


def render(item: dict[str, Any], found: dict[str, str]) -> str:
    """The notification (Telegram HTML)."""
    from navig_email._compat import escape_html as esc

    lines = [f"📌 <b>{esc(headline(item, found))}</b>"]
    if deadline := due_text(found):
        late = found["due"] < _received(item).isoformat()
        lines.append(f"⏰ <b>{esc(t('ask_late' if late else 'ask_due', due=deadline))}</b>")
    if found["quote"]:
        lines.append(f"<i>«{esc(found['quote'])}»</i>")
    # A forged "pay by tomorrow" must not look like a checked task.
    if item.get("auth") and item["auth"] != "pass":
        lines.append(f"⚠️ {esc(t('ask_unverified'))}")
    source = " · ".join(str(p) for p in (
        item.get("mailbox"), item.get("identity_label") or item.get("identity"), when(item.get("date"))) if p)
    if source:
        lines.append(f"✉️ {esc(source)}")
    return "\n".join(lines)


__all__ = ["PORTALS", "automatic", "due_text", "headline", "read", "render", "service"]
