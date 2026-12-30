"""Income declarations — what to declare, to whom, by when, and what was already declared.

A micro-entrepreneur declares the same money three times: to URSSAF and France Travail
every month, to CAF every quarter. All three count it by the day it **arrived**
(*encaissement*), never by the invoice or the month of work. The mistakes this module
exists to catch are the ones people actually make: declaring by invoice month, forgetting
a second bank, and typing 0 because the bank that was open showed nothing.

So a figure is only called ready when it can be justified:

* every bank listed in the rules has a statement that covers the whole month;
* every incoming line matched a rule — an unknown payment is reported, never ignored;
* no line is marked ``undecided``, and every foreign amount has an exchange rate.

What was declared is kept in ``finance/declarations.jsonl`` and compared with the bank, so
a declaration that no longer matches the money shows up as a mismatch.

**Nothing here signs in anywhere or submits anything.** It prepares and checks; a person
(or an agent, after that person's explicit yes) files the declaration.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from .mailroom import read_jsonl
from .space import PaperworkPaths

_log = logging.getLogger(__name__)

STATEMENTS_DIR = "finance/reports/bank"
RULES_FILE = "finance/declarations.yaml"
LOG_FILE = "finance/declarations.jsonl"

#: What an incoming line can be. Only ``turnover`` is declared; ``undecided`` blocks.
KINDS = ("turnover", "own", "benefit", "family", "refund", "other", "undecided")
UNCLASSIFIED = "unclassified"

SITES = {
    "urssaf": "URSSAF",
    "france-travail": "France Travail",
    "caf": "CAF",
}

# Status of one declaration, most urgent first.
MISMATCH = "mismatch"
LATE = "late"
NEEDS_DATA = "needs-data"
NEEDS_DECISION = "needs-decision"
READY = "ready"
UPCOMING = "upcoming"
DECLARED = "declared"
STATUSES = (MISMATCH, LATE, NEEDS_DATA, NEEDS_DECISION, READY, UPCOMING, DECLARED)
#: The ones that ask something of the operator today.
ACTIONABLE = (MISMATCH, LATE, NEEDS_DATA, NEEDS_DECISION, READY)

_CENT = Decimal("0.01")
_FX_URL = "https://api.frankfurter.dev/v1/{day}?base={currency}&symbols=EUR"

RateFn = Callable[[str, date], "Decimal | None"]


# ── months ──────────────────────────────────────────────────────────────────


def parse_month(value: str) -> str:
    """``YYYY-MM``, validated. Raises ``ValueError`` otherwise."""
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value or ""):
        raise ValueError(f"not a month: {value!r} (expected YYYY-MM)")
    return value


def shift_month(month: str, by: int) -> str:
    y, m = int(month[:4]), int(month[5:])
    n = y * 12 + (m - 1) + by
    return f"{n // 12:04d}-{n % 12 + 1:02d}"


def month_start(month: str) -> date:
    return date(int(month[:4]), int(month[5:]), 1)


def month_end(month: str) -> date:
    return month_start(shift_month(month, 1)) - timedelta(days=1)


def _next_weekday(day: date) -> date:
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


# ── bank statements ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Line:
    """One operation on one account, as the bank wrote it."""

    day: date
    amount: Decimal
    currency: str
    label: str


@dataclass
class Statement:
    path: Path
    lines: list[Line]
    #: The day the export was taken: nothing after it can be known from this file.
    exported: date

    @property
    def first(self) -> date | None:
        return min((x.day for x in self.lines), default=None)


def _decimal(raw: str) -> Decimal:
    s = re.sub(r"[\s\u00a0\u202f]", "", raw or "")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    return Decimal(s) if s else Decimal(0)


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252")


def parse_statement(text: str) -> list[Line]:
    """Read a Crédit Mutuel or Revolut CSV export. Raises ``ValueError`` for anything else.

    Revolut translates its headers and operation names into the app's language, so its
    file is recognised by shape (ten columns, a currency code in the eighth), not by
    words. A Revolut row without a completion date was cancelled or is still pending:
    that money did not arrive.
    """
    head = text.split("\n", 1)[0]
    delimiter = ";" if head.count(";") > head.count(",") else ","
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter) if any(c.strip() for c in r)]
    if not rows:
        raise ValueError("empty file")
    header, body = rows[0], rows[1:]
    out: list[Line] = []
    try:
        if delimiter == ";" and len(header) == 6 and header[0].strip() == "Date":
            for r in body:
                day = datetime.strptime(r[0].strip(), "%d/%m/%Y").date()
                out.append(Line(day, _decimal(r[2]) + _decimal(r[3]), "EUR", " ".join(r[4].split())))
            return out
        if delimiter == "," and len(header) == 10:
            for r in body:
                if not re.fullmatch(r"[A-Z]{3}", r[7].strip()):
                    raise ValueError(f"no currency code in {r[7]!r}")
                if not r[3].strip():
                    continue
                day = date.fromisoformat(r[3].strip()[:10])
                # Plain decimal point here, whatever the language.
                out.append(Line(day, Decimal(r[5].strip()), r[7].strip(),
                                " ".join(f"{r[0]} {r[4]}".split())))
            return out
    except (IndexError, ValueError, InvalidOperation) as exc:
        raise ValueError(f"unreadable statement line: {exc}") from exc
    raise ValueError("not a Crédit Mutuel or Revolut CSV export")


def load_statement(path: Path) -> Statement:
    """Read one export. The date in the file name (``YYYY-MM-DD-…``) is its export day."""
    lines = parse_statement(_decode(path.read_bytes()))
    m = re.match(r"(\d{4}-\d{2}-\d{2})(?!\d)", path.name)
    exported = date.fromisoformat(m.group(1)) if m else date.fromtimestamp(path.stat().st_mtime)
    return Statement(path, lines, exported)


def _merge(statements: Iterable[Statement]) -> list[Line]:
    """Overlapping exports of one account, each operation once.

    Two identical coffees on one day are two operations, so an operation is kept as many
    times as the fullest file shows it, not once.
    """
    merged: Counter[Line] = Counter()
    for s in statements:
        for line, n in Counter(s.lines).items():
            merged[line] = max(merged[line], n)
    return sorted(merged.elements(), key=lambda x: (x.day, x.label, x.amount))


# ── rules ───────────────────────────────────────────────────────────────────


@dataclass
class Rules:
    #: account name -> file-name glob inside the statements folder
    accounts: dict[str, str]
    #: (lower-case text to find in the label, kind), first match wins
    income: list[tuple[str, str]]
    sites: tuple[str, ...]
    #: any month in which the quarterly CAF declaration is due, 1-12
    caf_month: int | None = None
    #: first month to follow; what was declared before it is not asked about
    start: str | None = None

    def kind(self, label: str) -> str:
        low = label.lower()
        return next((k for text, k in self.income if text in low), UNCLASSIFIED)


EXAMPLE_RULES = """\
# Bank exports to read, by file name, in finance/reports/bank/.
accounts:
  credit-mutuel: "*credit-mutuel*.csv"
  revolut-eur: "*revolut-eur*.csv"

# What each incoming payment is. The first line whose text appears in the bank label wins.
# turnover | own | benefit | family | refund | other | undecided
income:
  - {match: "MY CLIENT", kind: turnover}
  - {match: "VIR CAF", kind: benefit}

# Which declarations you owe, and one month in which CAF asks for its quarter.
sites: [urssaf, france-travail, caf]
caf_month: 2

# Optional: the first month to follow.
start: 2026-01
"""


def load_rules(paths: PaperworkPaths) -> Rules:
    """Read ``finance/declarations.yaml``.

    Raises ``FileNotFoundError`` when it does not exist and ``ValueError`` when it says
    something this module does not understand: a typo in a rule must not turn into an
    amount.
    """
    import yaml

    path = paths.space_root / RULES_FILE
    if not path.exists():
        raise FileNotFoundError(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{RULES_FILE} is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{RULES_FILE} is empty")

    accounts = data.get("accounts")
    if not isinstance(accounts, dict) or not accounts:
        raise ValueError(f"{RULES_FILE}: `accounts` must list at least one bank export")
    income: list[tuple[str, str]] = []
    for rule in data.get("income") or []:
        text = str(rule.get("match") or "").strip().lower() if isinstance(rule, dict) else ""
        kind = rule.get("kind") if isinstance(rule, dict) else None
        if not text or kind not in KINDS:
            raise ValueError(f"{RULES_FILE}: bad income rule {rule!r} (kinds: {', '.join(KINDS)})")
        income.append((text, kind))
    sites = tuple(data.get("sites") or ())
    unknown = [s for s in sites if s not in SITES]
    if not sites or unknown:
        raise ValueError(f"{RULES_FILE}: `sites` must be among {', '.join(SITES)} (got {list(sites)})")
    caf_month = data.get("caf_month")
    if "caf" in sites and caf_month not in range(1, 13):
        raise ValueError(f"{RULES_FILE}: `caf_month` must be 1-12, a month in which CAF asks for the quarter")
    start = data.get("start")
    if start is not None:
        try:
            parse_month(str(start))
        except ValueError as exc:
            raise ValueError(f"{RULES_FILE}: `start` is {exc}") from exc
    return Rules({str(k): str(v) for k, v in accounts.items()}, income, sites, caf_month,
                 None if start is None else str(start))


# ── exchange rates ──────────────────────────────────────────────────────────


class RateBook:
    """ECB reference rates to EUR, kept on disk once read.

    Asks a public rate service for a currency and a day and nothing else. Without an
    answer the rate is ``None``, which the caller reports: a guess would be declared.
    """

    def __init__(self, cache: Path):
        self._cache = cache
        try:
            self._rates: dict[str, str] = json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._rates = {}

    def __call__(self, currency: str, day: date) -> Decimal | None:
        if currency == "EUR":
            return Decimal(1)
        key = f"{currency} {day.isoformat()}"
        if key not in self._rates:
            try:
                req = urllib.request.Request(_FX_URL.format(day=day.isoformat(), currency=currency),
                                             headers={"User-Agent": "navig-cabinet"})
                with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 — fixed https URL
                    self._rates[key] = str(json.loads(resp.read())["rates"]["EUR"])
            except (urllib.error.URLError, TimeoutError, ValueError, KeyError, TypeError) as exc:
                _log.warning("no exchange rate for %s: %s", key, exc)
                return None
            self._cache.parent.mkdir(parents=True, exist_ok=True)
            self._cache.write_text(json.dumps(self._rates, indent=1, sort_keys=True), encoding="utf-8")
        return Decimal(self._rates[key])


# ── one month of income ─────────────────────────────────────────────────────


@dataclass
class Receipt:
    account: str
    day: date
    label: str
    amount: Decimal
    currency: str
    kind: str
    #: ``None`` when no exchange rate could be read.
    eur: Decimal | None

    def as_dict(self) -> dict:
        return {"account": self.account, "date": self.day.isoformat(), "label": self.label,
                "amount": str(self.amount), "currency": self.currency, "kind": self.kind,
                "eur": None if self.eur is None else str(self.eur)}


@dataclass
class MonthIncome:
    month: str
    receipts: list[Receipt] = field(default_factory=list)
    #: accounts whose statements do not reach the end (or the start) of the month
    missing: list[str] = field(default_factory=list)

    def of(self, kind: str) -> list[Receipt]:
        return [r for r in self.receipts if r.kind == kind]

    def total(self, kind: str = "turnover") -> Decimal:
        return sum((r.eur for r in self.of(kind) if r.eur is not None), Decimal(0)).quantize(_CENT)

    @property
    def open_questions(self) -> list[Receipt]:
        """Lines that could change the figure: undecided, unknown, or without a rate."""
        return [r for r in self.receipts
                if r.kind in ("undecided", UNCLASSIFIED) or (r.kind == "turnover" and r.eur is None)]


class Books:
    """Every statement of the space, read once."""

    def __init__(self, paths: PaperworkPaths, rules: Rules, *, rate: RateFn | None = None):
        self.rules = rules
        self.rate: RateFn = rate or RateBook(paths.base / "fx.json")
        self.errors: list[str] = []
        folder = paths.space_root / STATEMENTS_DIR
        self._statements: dict[str, list[Statement]] = {}
        for name, pattern in rules.accounts.items():
            found: list[Statement] = []
            for f in sorted(folder.glob(pattern)) if folder.is_dir() else []:
                try:
                    found.append(load_statement(f))
                except (OSError, ValueError) as exc:
                    self.errors.append(f"{f.name}: {exc}")
            self._statements[name] = found
        self._lines = {name: _merge(st) for name, st in self._statements.items()}
        self._months: dict[str, MonthIncome] = {}

    def _covers(self, account: str, month: str) -> bool:
        """Does one export hold the whole month?

        It must have been taken after the month ended, and must not start after the
        month began — a file starting on the 12th says nothing about the 3rd.
        """
        return any(s.exported > month_end(month) and s.first is not None
                   and s.first <= month_start(month) for s in self._statements[account])

    def month(self, month: str) -> MonthIncome:
        if month not in self._months:
            out = MonthIncome(month)
            for account, lines in self._lines.items():
                if not self._covers(account, month):
                    out.missing.append(account)
                for x in lines:
                    if x.amount <= 0 or f"{x.day:%Y-%m}" != month:
                        continue
                    kind = self.rules.kind(x.label)
                    # Only lines that may be declared need a rate; the rest stay offline.
                    rate = self.rate(x.currency, x.day) if kind in ("turnover", "undecided", UNCLASSIFIED) else None
                    eur = None if rate is None else (x.amount * rate).quantize(_CENT, ROUND_HALF_UP)
                    out.receipts.append(Receipt(account, x.day, x.label, x.amount, x.currency, kind, eur))
            out.receipts.sort(key=lambda r: (r.day, r.account, r.label))
            self._months[month] = out
        return self._months[month]


# ── the declarations ────────────────────────────────────────────────────────


@dataclass
class Declaration:
    site: str
    #: the month (or, for CAF, the month the quarter is asked in) this declaration is for
    period: str
    #: the months whose income goes into it
    months: tuple[str, ...]
    opens: date
    due: date
    income: list[MonthIncome] = field(default_factory=list)
    declared: dict | None = None
    status: str = UPCOMING

    @property
    def amounts(self) -> dict[str, Decimal]:
        return {m.month: m.total() for m in self.income}

    @property
    def total(self) -> Decimal:
        return sum(self.amounts.values(), Decimal(0))

    @property
    def missing(self) -> list[str]:
        return sorted({a for m in self.income for a in m.missing})

    @property
    def questions(self) -> list[Receipt]:
        return [r for m in self.income for r in m.open_questions]

    def as_dict(self, today: date) -> dict:
        return {
            "site": self.site, "period": self.period, "months": list(self.months),
            "opens": self.opens.isoformat(), "due": self.due.isoformat(),
            "days_left": (self.due - today).days, "status": self.status,
            "turnover_eur": {m: str(v) for m, v in self.amounts.items()},
            "total_eur": str(self.total), "missing_statements": self.missing,
            "questions": [r.as_dict() for r in self.questions], "declared": self.declared,
        }


def schedule(site: str, period: str, *, caf_month: int | None = None) -> Declaration | None:
    """The declaration *site* wants for *period*, or ``None`` when it wants none.

    * URSSAF (monthly regime): opens on the 1st of the next month, due on its last day.
    * France Travail: opens on the 28th (the 26th in February), due on the 15th after.
    * CAF: every third month, for the fourth to the second month before it.

    A URSSAF date on a weekend moves to the next weekday; public holidays are not known
    here, so the date shown is never later than the real one.
    """
    after = shift_month(period, 1)
    if site == "urssaf":
        return Declaration(site, period, (period,), month_start(after), _next_weekday(month_end(after)))
    if site == "france-travail":
        start = month_start(period)
        opens = start.replace(day=26 if start.month == 2 else 28)
        return Declaration(site, period, (period,), opens, month_start(after).replace(day=15))
    if site == "caf":
        if caf_month is None or (month_start(period).month - caf_month) % 3:
            return None
        months = tuple(shift_month(period, -n) for n in (4, 3, 2))
        return Declaration(site, period, months, month_start(period), month_end(period))
    raise ValueError(f"unknown site: {site!r}")


def _declared_amounts(entry: dict) -> dict[str, Decimal]:
    return {m: Decimal(str(v)) for m, v in (entry.get("amounts") or {}).items()}


def _status(d: Declaration, today: date) -> str:
    if d.declared is not None:
        told = _declared_amounts(d.declared)
        # The sites take whole euros, so only a difference of a euro or more is real.
        # With a statement missing, the bank total is a floor: it can prove that too
        # little was declared, never that too much was.
        diffs = [m.total() - told.get(m.month, Decimal(0)) for m in d.income]
        wrong = any(x >= 1 for x in diffs) or (not d.missing and any(x <= -1 for x in diffs))
        # Undecided money counts too: a 0 beside an unexplained payment is not "fine".
        return MISMATCH if wrong or d.questions else DECLARED
    if today < d.opens:
        return UPCOMING
    if today > d.due:
        return LATE
    if d.missing:
        return NEEDS_DATA
    return NEEDS_DECISION if d.questions else READY


def read_log(paths: PaperworkPaths) -> dict[tuple[str, str], dict]:
    """Latest record per (site, period): a correction replaces what it corrects."""
    return {(r["site"], r["period"]): r for r in read_jsonl(paths.space_root / LOG_FILE)
            if r.get("site") and r.get("period")}


def review(
    paths: PaperworkPaths,
    books: Books,
    *,
    today: date,
    since: str | None = None,
) -> list[Declaration]:
    """Every declaration from *since* that has a date by now, plus the next one of each site.

    Without *since*: the last three months, but nothing before the rules' ``start``.
    """
    this = f"{today:%Y-%m}"
    first = parse_month(since) if since else max(shift_month(this, -3), books.rules.start or "")
    log = read_log(paths)
    out: list[Declaration] = []
    for site in books.rules.sites:
        upcoming = False
        period = first
        while not upcoming and period <= shift_month(this, 3):
            d = schedule(site, period, caf_month=books.rules.caf_month)
            if d is not None:
                d.income = [books.month(m) for m in d.months]
                d.declared = log.get((site, period))
                d.status = _status(d, today)
                upcoming = d.status == UPCOMING
                out.append(d)
            period = shift_month(period, 1)
    return sorted(out, key=lambda d: (STATUSES.index(d.status), d.due, d.site))


def record(
    paths: PaperworkPaths,
    site: str,
    period: str,
    amounts: dict[str, Decimal],
    *,
    caf_month: int | None = None,
    hours: int | None = None,
    receipt: str = "",
    note: str = "",
    at: datetime | None = None,
) -> dict:
    """Append what was declared. Earlier records stay in the file as history."""
    if site not in SITES:
        raise ValueError(f"unknown site: {site!r} (one of {', '.join(SITES)})")
    d = schedule(site, parse_month(period), caf_month=caf_month)
    if d is None:
        raise ValueError(f"{SITES[site]} asks for no declaration in {period}")
    if set(amounts) != set(d.months):
        raise ValueError(f"amounts are needed for exactly: {', '.join(d.months)}")
    if any(v < 0 for v in amounts.values()):
        raise ValueError("a declared amount cannot be negative")
    entry = {
        "site": site, "period": period,
        "amounts": {m: str(amounts[m]) for m in d.months},
        "hours": hours, "receipt": receipt, "note": note,
        "recorded_at": (at or datetime.now()).isoformat(timespec="seconds"),
    }
    path = paths.space_root / LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


# ── the message ─────────────────────────────────────────────────────────────


def what_next(d: Declaration) -> str:
    """One plain sentence: what this declaration needs from the operator."""
    if d.status == MISMATCH:
        told = sum(_declared_amounts(d.declared or {}).values(), Decimal(0))
        if d.questions:
            return f"declared {told:.2f}, but {len(d.questions)} payment(s) are not explained"
        return f"declared {told:.2f}, the bank shows {d.total:.2f}"
    if d.status == LATE:
        return "the date has passed and nothing is recorded as declared"
    if d.status == NEEDS_DATA:
        return f"bank export needed: {', '.join(d.missing)}"
    if d.status == NEEDS_DECISION:
        return f"decide what {len(d.questions)} payment(s) are"
    if d.status == READY:
        hours = " · hours worked needed" if d.site == "france-travail" else ""
        return f"check and declare{hours}"
    if d.status == UPCOMING:
        return f"opens {d.opens.isoformat()}"
    if d.missing:
        return f"declared, not checked: no bank export for {', '.join(d.missing)}"
    return "declared, matches the bank"


def message(items: Iterable[Declaration], *, today: date) -> str:
    """The Telegram / Feed text for what needs the operator, or ``""`` when nothing does.

    Amounts and dates only: a bank label can name a person, and this leaves the machine.
    """
    todo = [d for d in items if d.status in ACTIONABLE]
    if not todo:
        return ""
    icon = {MISMATCH: "🔴", LATE: "🔴", NEEDS_DATA: "🟠", NEEDS_DECISION: "🟠", READY: "🟢"}
    lines = [f"🧾 <b>Declarations</b>: {len(todo)} need you"]
    for d in todo:
        left = (d.due - today).days
        when = f"by {d.due.isoformat()}" + (f" ({left} d left)" if left >= 0 else " (passed)")
        lines.append(f"{icon[d.status]} <b>{SITES[d.site]}</b> {d.period} · {d.total:.2f} EUR · {when}\n"
                     f"   {what_next(d)}")
    lines.append("Nothing is sent without your yes.")
    return "\n".join(lines)
