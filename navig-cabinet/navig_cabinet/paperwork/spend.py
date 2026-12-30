"""What the suppliers were paid: invoice totals by vendor and period, read from the files.

A wrong total is worse than a missing one, so an amount is taken only next to a label that
names it (direct debit, "net à payer", "total TTC", "total"). Anything else is listed as
"no total" with the reason, never guessed and never counted as zero. In particular a company's
share capital, the pre-tax subtotal and the tax line are not totals.

Nothing here writes: the command writes only the file named with ``--out``.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .extract import READABLE, extract_text, sha256_file

#: Where a space keeps what it received from suppliers.
RECEIVED_DIRS = ("finance/invoices/received", "finance/expenses")

#: A text file this big is a dump or a saved web page, not an invoice.
MAX_TEXT_BYTES = 500_000
_TEXT_SUFFIXES = {".html", ".htm", ".md", ".txt", ".csv", ".json", ".xml"}

_AMOUNT = re.compile(
    r"(?<![\d.,])((?:(?<!\d)[-\u2212\u2013]\s?(?:eur|usd|[€$£¤])?\s?)?\d{1,3}(?:[ \u00a0\u202f.,]\d{3})+[.,]\d{2}|(?:(?<!\d)[-\u2212\u2013]\s?(?:eur|usd|[€$£¤])?\s?)?\d+[.,]\d{2})(?!\d|[.,]\d|\s*%)(-(?!\d))?"
)
_LEADING_AMOUNT = re.compile(r"^\s*[-\u2212\u2013]?\s*(?:eur|usd|[€$£¤])?\s*-?\d[\d .,\u00a0\u202f]*[.,]\d{2}(?!\d)")

# Some PDF fonts map the accented letters wrongly ("prØlevØ"), so any character stands for them.
_DEBIT = re.compile(r"montant pr.lev. le \d")
_DUE = re.compile(r"net a payer|total a payer|montant a payer|amount due|total due|grand total|pour la somme de")
_TTC = re.compile(r"total ttc|montant ttc|montant total ttc|montant global|total \(tax incl")
_TOTAL = re.compile(
    r"^\W*total\b(?!\W*(?:ht\b|h\.t|tax|tva|vat\b|products?\b|excl|discount|remise|des?\b|du\b|pour\b))"
)
# "avoir" is also a verb, so it counts only as a title or before a number.
_CREDIT = re.compile(r"^\W*(?:facture d.avoir|avoir(?:\s*(?:n[°o]?|numero)\s*:?\s*[a-z0-9/-]*\d.*|\W*)$)|note de credit|credit (?:note|memo)\b", re.M)
_INVOICE_NO = re.compile(r"facture\s*(?:no|n°|nº|numero)\s*:?\s*([a-z0-9][a-z0-9\-/]{4,})")

_GENERIC_WORDS = {"invoice", "facture", "receipt", "recu", "scan", "img", "vendeur", "inconnu"}


@dataclass
class SupplierInvoice:
    file: str
    vendor: str
    date: str
    amount: float | None = None
    currency: str = ""
    label: str = ""
    snippet: str = ""
    note: str = ""


def _fold(line: str) -> str:
    decomposed = unicodedata.normalize("NFKD", line)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def _fold_lines(text: str) -> str:
    return "\n".join(_fold(ln.strip()) for ln in text.splitlines())


def _to_float(raw: str) -> float:
    digits = re.sub(r"[^\d.,]", "", raw)
    cut = max(digits.rfind(","), digits.rfind("."))
    return float(re.sub(r"[.,]", "", digits[:cut]) + "." + digits[cut + 1 :])


def _amounts(line: str) -> list[float]:
    """Amounts on *line*; one written with a minus (before or right after it) is negative."""
    return [
        -_to_float(m[1]) if m[2] or m[1][0] in "-\u2212\u2013" else _to_float(m[1]) for m in _AMOUNT.finditer(line)
    ]


def _after_label(lines: list[str], index: int, end: int) -> list[float]:
    """Amounts on the label's line, else in the first run of amount lines below it."""
    found = _amounts(lines[index][end:])
    if found:
        return found
    run: list[float] = []
    for line in lines[index + 1 : index + 11]:
        if _LEADING_AMOUNT.match(line):
            run.extend(_amounts(line))
        elif run:
            break
    return run


def find_total(text: str) -> tuple[float | None, str, int]:
    """``(total, label kind, line index)`` for one invoice's text, or ``(None, "", -1)``."""
    lines = [_fold(ln.strip()) for ln in text.splitlines() if ln.strip()]
    # The debit is the money that left the account. The first one is this invoice's: telecom
    # bills end with a sample page and an earlier month carrying the same label.
    for i, line in enumerate(lines):
        match = _DEBIT.search(line)
        if match:
            found = [v for v in _after_label(lines, i, match.end()) if v > 0]
            if found:
                return found[0], "debit", i
            break
    for kind, pattern in (("due", _DUE), ("total ttc", _TTC), ("total", _TOTAL)):
        hits: list[tuple[float, int]] = []
        for i, line in enumerate(lines):
            match = pattern.search(line)
            if not match:
                continue
            found = [v for v in _after_label(lines, i, match.end()) if v > 0]
            if found:
                hits.append((max(found), i))
        if hits:
            # A bare "Total" closes the page, so the last one is the invoice's.
            value, index = hits[-1] if kind == "total" else max(hits)
            return value, kind, index
    return None, "", -1


def is_credit(text: str) -> bool:
    """A credit note: it says so, or a labelled total is negative."""
    lines = [_fold(ln.strip()) for ln in text.splitlines() if ln.strip()]
    if _CREDIT.search(_fold_lines(text)):
        return True
    return any(
        value < 0
        for i, line in enumerate(lines)
        for pattern in (_DEBIT, _DUE, _TTC, _TOTAL)
        if (match := pattern.search(line))
        for value in _after_label(lines, i, match.end())
    )


def _currency(text: str, index: int) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    near = " ".join(lines[max(index, 0) : index + 3])
    for haystack in (near, text):
        low = haystack.lower()
        if "€" in low or "¤" in low or re.search(r"\beur(?:os?)?\b", low):
            return "EUR"
        if "$" in low or re.search(r"\busd\b", low):
            return "USD"
        if "£" in low or re.search(r"\bgbp\b", low):
            return "GBP"
        if re.search(r"\bchf\b", low):
            return "CHF"
    # No currency anywhere: some fonts lose the euro sign. French VAT wording settles it.
    return "EUR" if re.search(r"\btva\b", text, re.I) else "?"


def vendor_of(path: Path) -> str:
    stem = re.sub(r"^\d{4}-?\d{2}-?\d{2}[ _-]*", "", path.stem)
    stem = re.sub(r"[ _-](?=[0-9a-f]*\d)[0-9a-f]{6,10}$", "", stem)
    words = [
        w
        for w in re.split(r"[ _-]+", stem.lower())
        if w and w not in _GENERIC_WORDS and sum(c.isdigit() for c in w) * 2 < len(w)
    ]
    return " ".join(words) or "unknown"


def date_of(path: Path) -> str:
    match = re.match(r"(\d{4})-?(\d{2})-?(\d{2})", path.name)
    return "-".join(match.groups()) if match else ""


def read_invoice(path: Path, *, ocr: bool = True) -> SupplierInvoice:
    row = SupplierInvoice(file=str(path), vendor=vendor_of(path), date=date_of(path))
    if path.suffix.lower() in _TEXT_SUFFIXES and path.stat().st_size > MAX_TEXT_BYTES:
        row.note = "not read: too large to be an invoice"
        return row
    extracted = extract_text(path, ocr=ocr, max_pages=10)
    text = extracted.text
    if not text.strip():
        row.note = "no readable text" + (f": {extracted.errors[0]}" if extracted.errors else "")
        return row
    numbers = {n for n in _INVOICE_NO.findall(_fold(text)) if any(c.isdigit() for c in n)}
    if len(numbers) > 1:
        row.note = f"{len(numbers)} invoices in one file: split it to count them"
        return row
    value, kind, index = (None, "", -1) if _CREDIT.search(_fold_lines(text)) else find_total(text)
    if value is None:
        row.note = "credit note: not counted" if is_credit(text) else "no labelled total"
        return row
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    row.amount, row.label = round(value, 2), kind
    row.currency = _currency(text, index)
    row.snippet = lines[index][:120] if 0 <= index < len(lines) else ""
    return row


def invoice_files(folders: list[Path]) -> list[Path]:
    return sorted(
        p
        for folder in folders
        if folder.is_dir()
        for p in folder.rglob("*")
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in READABLE
    )


def collect(folders: list[Path], *, ocr: bool = True) -> list[SupplierInvoice]:
    """One row per file. A byte-identical copy is named and not counted twice."""
    rows: list[SupplierInvoice] = []
    seen: dict[str, str] = {}
    for path in invoice_files(folders):
        digest = sha256_file(path)
        if digest and digest in seen:
            rows.append(
                SupplierInvoice(str(path), vendor_of(path), date_of(path), note=f"copy of {seen[digest]}")
            )
            continue
        if digest:
            seen[digest] = path.name
        rows.append(read_invoice(path, ocr=ocr))
    return rows


def period_of(date: str, by: str) -> str:
    if not date:
        return "undated"
    if by == "month":
        return date[:7]
    if by == "quarter":
        return f"{date[:4]}-Q{(int(date[5:7]) - 1) // 3 + 1}"
    return date[:4]


def totals(rows: list[SupplierInvoice], *, by: str = "year") -> list[dict]:
    """Vendor x period x currency sums. Currencies are never added together."""
    buckets: dict[tuple[str, str, str], list[float]] = {}
    for r in rows:
        if r.amount is not None:
            buckets.setdefault((period_of(r.date, by), r.vendor, r.currency), []).append(r.amount)
    return [
        {"period": p, "vendor": v, "currency": c, "invoices": len(a), "total": round(sum(a), 2)}
        for (p, v, c), a in sorted(buckets.items(), key=lambda kv: (kv[0][0], -sum(kv[1])))
    ]
