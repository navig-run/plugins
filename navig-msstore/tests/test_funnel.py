"""Store funnel math — installs → paid → conversion → headroom.

Pins the arithmetic that turns the read-only Partner-Center ledger into a decision:
which app has demand it fails to convert, and how many dollars sit behind that gap.
Also pins the honesty rules: a missing ledger is an error (not an empty report), an
add-on without a parent is reported (not silently dropped), and a sub-``MIN_INSTALLS``
app cannot become the "best conversion" benchmark.
"""

from __future__ import annotations

import datetime as dt
import sqlite3

import pytest

from navig_msstore import funnel as F

TODAY = dt.date(2026, 10, 22)


def product(pid: str, name: str, *, kind: str = "app", ext: str | None = None, parent: str | None = None):
    return {
        "id": pid,
        "external_id": ext or f"EXT-{pid}",
        "parent_external_id": parent,
        "name": name,
        "type": kind,
    }


def row(pid: str, period: str, units: int, gross: float = 0.0):
    return {"product_id": pid, "period": period, "units": units, "gross": gross, "net": round(gross * 0.85, 4)}


def test_conversion_money_and_per_thousand():
    products = {
        "a": product("a", "Matrix"),
        "a-pro": product("a-pro", "MatrixPro", kind="durable", parent="EXT-a"),
    }
    rows = [
        row("a", "2026-08", 600, 0.0),
        row("a", "2026-09", 400, 0.0),
        row("a-pro", "2026-08", 60, 343.8),
        row("a-pro", "2026-09", 40, 229.2),
    ]
    report = F.build_funnel(products, rows, days=365, today=TODAY)
    app = report["apps"][0]
    assert app["installs"] == 1000
    assert app["paid"] == 100
    assert app["conversion_pct"] == 10.0
    assert app["gross"] == 573.0
    assert app["usd_per_1k_installs"] == 573.0
    assert app["avg_price_usd"] == 5.73
    assert report["totals"]["conversion_pct"] == 10.0
    assert report["totals"]["top_sku_share_pct"] == 100.0
    assert report["best_conversion"]["app"] == "Matrix"


def test_window_excludes_rows_outside_it():
    products = {"a": product("a", "Matrix"), "p": product("p", "Pro", kind="durable", parent="EXT-a")}
    rows = [
        row("a", "2026-01", 5000),  # outside a 30-day October window
        row("a", "2026-10", 100),
        row("p", "2026-10", 10, 57.3),
    ]
    report = F.build_funnel(products, rows, days=30, today=TODAY)
    assert report["apps"][0]["installs"] == 100
    assert report["apps"][0]["paid"] == 10


def test_headroom_is_the_conversion_gap_times_price():
    products = {
        "best": product("best", "Best"),
        "best-pro": product("best-pro", "BestPro", kind="durable", parent="EXT-best"),
        "weak": product("weak", "Weak"),
        "weak-pro": product("weak-pro", "WeakPro", kind="durable", parent="EXT-weak"),
    }
    rows = [
        row("best", "2026-09", 1000),
        row("best-pro", "2026-09", 100, 600.0),  # 10 %
        row("weak", "2026-09", 1000),
        row("weak-pro", "2026-09", 20, 100.0),  # 2 % — 8 points of gap over 1 000 installs at $5
    ]
    report = F.build_funnel(products, rows, days=365, today=TODAY)
    by_name = {a["app"]: a for a in report["apps"]}
    assert by_name["Weak"]["headroom_usd"] == pytest.approx(400.0, abs=1.0)
    assert by_name["Best"]["headroom_usd"] == 0.0


def test_tiny_app_cannot_become_the_benchmark():
    products = {
        "tiny": product("tiny", "Tiny"),
        "tiny-pro": product("tiny-pro", "TinyPro", kind="durable", parent="EXT-tiny"),
        "big": product("big", "Big"),
        "big-pro": product("big-pro", "BigPro", kind="durable", parent="EXT-big"),
    }
    rows = [
        row("tiny", "2026-09", 10),
        row("tiny-pro", "2026-09", 10, 50.0),  # 100 % on 10 installs — noise
        row("big", "2026-09", 1000),
        row("big-pro", "2026-09", 50, 250.0),  # 5 %
    ]
    report = F.build_funnel(products, rows, days=365, today=TODAY, min_installs=50)
    assert report["best_conversion"]["app"] == "Big"


def test_orphan_addon_is_reported_not_dropped():
    products = {"p": product("p", "LostPro", kind="durable", parent="EXT-missing")}
    rows = [row("p", "2026-09", 3, 15.0)]
    report = F.build_funnel(products, rows, days=365, today=TODAY)
    assert report["orphan_addons"] == ["LostPro"]
    assert report["apps"] == []


def test_duplicates_and_unpublished_apps_are_surfaced():
    products = {
        "a": product("a", "Gaze Ink"),
        "b": product("b", "gazeink"),
        "x": product("x", "Dead App"),
        "d1": product("d1", "AuroraPro", kind="durable", parent="EXT-a"),
        "d2": product("d2", "AuroraPro", kind="durable", parent="EXT-a"),
    }
    rows = [row("a", "2026-09", 100), row("d1", "2026-09", 1, 4.99)]
    report = F.build_funnel(products, rows, days=365, today=TODAY)
    assert "AuroraPro x2" in report["duplicates"]
    assert any("gazeink x2" in d for d in report["duplicates"])
    assert "Dead App" in report["unpublished_apps"]


def test_paid_app_units_count_as_sales():
    products = {"a": product("a", "Paid App")}
    rows = [row("a", "2026-09", 3, 29.97)]
    report = F.build_funnel(products, rows, days=365, today=TODAY)
    app = report["apps"][0]
    assert app["installs"] == 3 and app["paid"] == 3
    assert app["conversion_pct"] == 100.0


def test_month_range_includes_today_month():
    assert F._month_range(1, dt.date(2026, 10, 22)) == ["2026-10"]
    assert F._month_range(30, dt.date(2026, 10, 22)) == ["2026-09", "2026-10"]
    assert F._month_range(400, dt.date(2026, 10, 22))[0] == "2025-09"


def make_ledger(path):
    con = sqlite3.connect(path)
    con.executescript(
        """
        create table project_products (id text, external_id text, parent_external_id text,
                                       name text, type text);
        create table product_revenue (product_id text, period text, units integer,
                                      gross_cents integer, net_cents integer);
        """
    )
    con.executemany(
        "insert into project_products values (?,?,?,?,?)",
        [
            ("h1", "9APP", None, "Matrix", "app"),
            ("h2", "9PRO", "9APP", "MatrixPro", "durable"),
        ],
    )
    con.executemany(
        "insert into product_revenue values (?,?,?,?,?)",
        [
            ("h1", "2026-09", 1000, 0, 0),
            ("h2", "2026-09", 100, 57300, 48705),
        ],
    )
    con.commit()
    con.close()


def test_load_ledger_reads_products_and_revenue(tmp_path):
    db = tmp_path / "bizops.db"
    make_ledger(db)
    data = F.load_ledger(db)
    assert data["products"]["h1"]["name"] == "Matrix"
    assert data["products"]["h2"]["parent_external_id"] == "9APP"
    assert len(data["rows"]) == 2
    assert data["rows"][1]["gross"] == 573.0


def test_load_ledger_missing_file_is_an_error(tmp_path):
    with pytest.raises(F.LedgerUnavailable):
        F.load_ledger(tmp_path / "nope.db")


def test_load_ledger_not_a_database_is_an_error(tmp_path):
    bad = tmp_path / "bad.db"
    bad.write_text("not sqlite", encoding="utf-8")
    with pytest.raises(F.LedgerUnavailable):
        F.load_ledger(bad)


def test_rows_from_sales_builds_the_same_funnel_shape():
    from navig_msstore.sales import Sale

    sales = [
        Sale("APP", "Matrix", "APP", "Matrix", "2026-09-03", 100, 0.0, paid=False),
        Sale("APP", "Matrix", "ADDON", "Matrix Pro", "2026-09-03", 10, 57.3, paid=True),
        Sale("APP", "Matrix", "ADDON", "Matrix Pro", "2026-09-04", 5, 28.65, paid=True),
    ]
    products, rows = F.rows_from_sales(sales)
    assert set(products) == {"APP", "ADDON"}
    assert products["ADDON"]["type"] == "durable"
    assert products["ADDON"]["parent_external_id"] == "APP"
    addon_rows = [r for r in rows if r["product_id"] == "ADDON"]
    assert len(addon_rows) == 1  # two days folded into one month
    assert addon_rows[0]["units"] == 15
    assert addon_rows[0]["gross"] == pytest.approx(85.95)
    assert addon_rows[0]["net"] == pytest.approx(73.06, abs=0.01)

    report = F.build_funnel(products, rows, days=365, today=TODAY)
    assert report["apps"][0]["conversion_pct"] == 15.0
    assert report["totals"]["gross_usd"] == pytest.approx(85.95)


def test_rows_from_sales_skips_malformed_rows():
    from navig_msstore.sales import Sale

    sales = [
        Sale("", "Nameless", "", "x", "2026-09-03", 5, 0.0, paid=False),  # no app id
        Sale("APP", "Matrix", "APP", "Matrix", "", 5, 0.0, paid=False),  # no date
    ]
    products, rows = F.rows_from_sales(sales)
    assert products == {} and rows == []


