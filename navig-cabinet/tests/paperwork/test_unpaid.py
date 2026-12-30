"""`navig paperwork unpaid`: what is still owed, counted from today."""

from __future__ import annotations

import csv
import json
from datetime import date, timedelta

import pytest
from navig_cabinet.paperwork import register
from navig_cabinet.paperwork.commands.paperwork import paperwork_app
from navig_cabinet.paperwork.space import PaperworkPaths
from typer.testing import CliRunner

TODAY = date(2026, 3, 1)


def row(date_="2026-01-01", status="unpaid", amount="2.000,00", **kw):
    return {"date": date_, "status": status, "amount_eur": amount, "client": "ACME", **kw}


def test_oldest_first_and_paid_or_cancelled_left_out():
    items = register.owed({
        "new": row("2026-02-19"), "old": row("2025-03-01"), "done": row(status="paid"),
        "void": row(status="cancelled"), "blank": row("", status=""),
    }, today=TODAY)
    assert [(o.invoice_id, o.days, o.status) for o in items] == [
        ("blank", None, "unknown"), ("old", 365, "unpaid"), ("new", 10, "unpaid"),
    ]
    assert items[1].amount == 2000.0


@pytest.fixture
def space(tmp_path, monkeypatch):
    paths = PaperworkPaths(tmp_path)
    monkeypatch.setattr("navig_cabinet.paperwork.space.paths_for", lambda _space: paths)
    return paths


def _register(paths, rows):
    path = paths.space_root / register.REGISTER_CSV
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(register.COLUMNS))
        w.writeheader()
        w.writerows({"invoice_id": k, **v} for k, v in rows.items())
    return path


def test_command_counts_from_the_real_today_and_changes_nothing(space):
    issued = (date.today() - timedelta(days=40)).isoformat()
    path = _register(space, {"INV-000001-26": row(issued), "INV-000002-26": row(status="paid")})
    filed = path.parent / "issued" / "2026"
    filed.mkdir(parents=True)
    for name in ("INV-000001-26-ACME.pdf", "INV-000003-26-ACME.pdf"):
        (filed / name).write_bytes(b"x")
    before = path.read_bytes()
    result = CliRunner().invoke(paperwork_app, ["unpaid", "--json"])
    data = json.loads(result.output)
    assert (data["count"], data["total_eur"], data["invoices"][0]["days"]) == (1, 2000.0, 40)
    assert data["missing_from_register"] == ["INV-000003-26"]
    assert path.read_bytes() == before
    assert "INV-000003-26" in CliRunner().invoke(paperwork_app, ["unpaid"]).output


def test_no_register_is_an_error_not_nothing_owed(space):
    assert CliRunner().invoke(paperwork_app, ["unpaid"]).exit_code == 1
