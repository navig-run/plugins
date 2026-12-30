"""`navig paperwork spend`: a total is read next to its label, or it is not counted."""

from __future__ import annotations

import json

import pytest
from navig_cabinet.paperwork import spend
from navig_cabinet.paperwork.commands.paperwork import paperwork_app
from typer.testing import CliRunner


@pytest.mark.parametrize(
    ("text", "total"),
    [
        # Share capital is not a total; neither is the pre-tax figure or the tax.
        ("SA au capital de 2 500 000,00 €\nTotal HT 100,00 €\nTotal TTC 120,00 €", 120.00),
        # A telecom bill: the first debit, not the sample page further down.
        ("Montant prØlevØ le 4 août 2020 10,00\nTVA 1,67\nMontant prélevé le 1 mai 2019 99,00", 10.00),
        ("Total Products €1,000.00\nTotal (Tax excl.) €1,000.00\nTotal Tax €200.00\nTotal €1,200.00", 1200.00),
        # Labels and values in separate columns.
        ("NET A PAYER\n0,00 €\n01/02/2020\nMontant HT\nMontant TTC\nVotre règlement\n50,00\n10,00\n60,00", 60.00),
        ("Total: $12.50", 12.50),
        ("Utility Co, au capital de 9 000 000 euros\nAttestation", None),
        ("Total HT 20,00 %", None),
    ],
)
def test_find_total(text, total):
    assert spend.find_total(text)[0] == total


def test_vendor_and_date_from_name(tmp_path):
    assert spend.vendor_of(tmp_path / "2020-01-02-hostco-1a2b3c4d.pdf") == "hostco"
    assert spend.vendor_of(tmp_path / "20200102-101010.pdf") == "unknown"
    assert spend.date_of(tmp_path / "20200102-101010.pdf") == "2020-01-02"


def _make(folder):
    folder.mkdir()
    (folder / "2025-01-05-acme.txt").write_text("Invoice\nTotal TTC 120,00 EUR\n", encoding="utf-8")
    (folder / "2025-02-05-acme.txt").write_text("Invoice\nTotal: $10.00\n", encoding="utf-8")
    (folder / "2025-03-05-acme-copy.txt").write_text("Invoice\nTotal TTC 120,00 EUR\n", encoding="utf-8")
    (folder / "note.txt").write_text("nothing to pay here\n", encoding="utf-8")
    (folder / "facture-many.txt").write_text(
        "Facture no : 2025-00801\nTotal TTC 5,00\nFacture no : 2025-00848\nTotal TTC 6,00\n", encoding="utf-8"
    )


def test_totals_keep_currencies_apart_and_name_what_is_left_out(tmp_path):
    _make(tmp_path / "in")
    rows = spend.collect([tmp_path / "in"])
    assert spend.totals(rows) == [
        {"period": "2025", "vendor": "acme", "currency": "EUR", "invoices": 1, "total": 120.0},
        {"period": "2025", "vendor": "acme", "currency": "USD", "invoices": 1, "total": 10.0},
    ]
    notes = sorted(r.note.split(":")[0] for r in rows if r.amount is None)
    assert notes == ["2 invoices in one file", "copy of 2025-01-05-acme.txt", "no labelled total"]


def test_command_writes_only_with_out(tmp_path):
    _make(tmp_path / "in")
    before = sorted(p.name for p in tmp_path.rglob("*"))
    result = CliRunner().invoke(paperwork_app, ["spend", "--folder", str(tmp_path / "in"), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout.strip().splitlines()[-1])["with_total"] == 2
    assert sorted(p.name for p in tmp_path.rglob("*")) == before

    out = tmp_path / "result.json"
    result = CliRunner().invoke(paperwork_app, ["spend", "--folder", str(tmp_path / "in"), "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert len(json.loads(out.read_text(encoding="utf-8"))["invoices"]) == 5


def test_missing_folder_fails(tmp_path):
    result = CliRunner().invoke(paperwork_app, ["spend", "--folder", str(tmp_path / "nope")])
    assert result.exit_code == 1


@pytest.mark.parametrize(
    "text",
    [
        "Total TTC -120,00 EUR",
        "Total TTC \u2212 120,00 \u20ac",
        "Total TTC 120,00- EUR",
        "Net \u00e0 payer\n-120,00 \u20ac",
        "Total: -$12.50",
        "Avoir n\u00b0 2025-17\nTotal TTC 120,00 EUR",
        "FACTURE D'AVOIR\nTotal TTC 120,00 EUR",
        "Credit note 17\nTotal: $12.50",
    ],
)
def test_a_credit_note_is_never_counted_as_spending(tmp_path, text):
    path = tmp_path / "2025-01-05-acme.txt"
    path.write_text(text, encoding="utf-8")
    row = spend.read_invoice(path)
    assert (row.amount, row.note) == (None, "credit note: not counted")


def test_minus_signs_that_are_not_credits(tmp_path):
    path = tmp_path / "2025-01-05-acme.txt"
    path.write_text("Avoir un compte client\nRemise -10,00\nTotal TTC 120,00 EUR\n", encoding="utf-8")
    assert spend.read_invoice(path).amount == 120.0
