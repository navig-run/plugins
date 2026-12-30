"""Listing audit, competitors, prices, monthly funnel and the window verdict. No network."""

from __future__ import annotations

import datetime as dt
import io
import json

import pytest
from typer.testing import CliRunner

from navig_msstore import app, listing, market, storepages, window
from navig_msstore import funnel as F

TODAY = dt.date(2026, 3, 15)
PRODUCTS = {
    "a": {"id": "a", "external_id": "9AAAAAAAAAAA", "parent_external_id": None, "name": "App", "type": "app"},
    "p": {"id": "p", "external_id": "9PPPPPPPPPPP", "parent_external_id": "9AAAAAAAAAAA", "name": "Pro", "type": "durable"},
}
ROWS = [
    {"product_id": "a", "period": "2026-02", "units": 100, "gross": 0.0, "net": 0.0},
    {"product_id": "p", "period": "2026-02", "units": 5, "gross": 25.0, "net": 20.0},
    {"product_id": "a", "period": "2026-03", "units": 200, "gross": 0.0, "net": 0.0},
    {"product_id": "gone", "period": "2026-03", "units": 9, "gross": 9.0, "net": 9.0},
]


def test_monthly_skips_what_left_the_ledger_and_names_unknown_ids():
    report = F.monthly(PRODUCTS, ROWS, days=60, today=TODAY, app_ids=["9AAAAAAAAAAA", "9ZZZZZZZZZZZ"])
    assert report["unknown_app_ids"] == ["9ZZZZZZZZZZZ"]
    series = {m["month"]: m for m in report["apps"][0]["series"]}
    assert (series["2026-02"]["paid"], series["2026-02"]["conversion_pct"]) == (5, 5.0)
    assert (series["2026-03"]["installs"], series["2026-03"]["paid"]) == (200, 0)


def test_listing_reads_the_fields_the_catalog_really_sends():
    product = {
        "LocalizedProperties": [{
            "ProductDescription": "x" * 500,
            "ShortDescription": "y" * 90,
            "CMSVideos": [{"DASH": "u"}],
            "SupportUri": "",
            "PublisherWebsiteUri": "https://example.com",
            "Images": [
                {"ImagePurpose": "Screenshot", "Caption": "01-green", "Uri": "//img/1"},
                {"ImagePurpose": "Screenshot", "Caption": "", "Uri": "//img/2"},
                {"ImagePurpose": "Tile", "Caption": ""},
            ],
        }]
    }
    signals = listing.listing_signals(product)
    assert signals["description_chars"] == 500 and signals["has_trailer"]
    assert signals["screenshot_urls"][0] == "https://img/1"
    assert listing.findings(signals) == [
        "no support link", "screenshots without caption", "captions look like file names",
        "fewer than 8 screenshots",
    ]


def test_near_black_screenshot_fails_the_folder_check(tmp_path):
    image = pytest.importorskip("PIL.Image")
    for name, level in (("black.png", 0), ("grey.png", 120)):
        buffer = io.BytesIO()
        image.new("L", (64, 36), level).save(buffer, "PNG")
        (tmp_path / name).write_bytes(buffer.getvalue())
    by_name = {s["name"]: s for s in listing.check_folder(tmp_path)}
    assert by_name["black.png"]["near_black"] and not by_name["grey.png"]["near_black"]
    result = CliRunner().invoke(app, ["listing", "audit", "--screenshots", str(tmp_path)])
    assert result.exit_code == 1 and "1 near black" in result.output


def test_competitors_marks_own_and_lists_failed_queries(monkeypatch):
    def search(query, _market):
        if query == "bad":
            raise storepages.StorePageError("HTTP 500", 500)
        return [{"ProductId": "A", "Title": "Rain", "RatingsCount": "77", "AverageRating": "4.4"},
                {"ProductId": "B", "Title": "Paint", "RatingsCount": "900"}]

    monkeypatch.setattr(storepages, "search", search)
    monkeypatch.setattr(storepages, "pause", lambda: None)
    report = market.competitors(["rain", "bad"], own={"A"}, match="nothing")
    assert [(r["product_id"], r["ratings"], r["ours"]) for r in report["products"]] == [("A", 77, True)]
    assert report["failed"] == {"bad": "HTTP 500"}


def test_verdicts():
    assert window.decide(0.05, 8000, 0.03, 8000) == "significant decline (revert)"
    assert window.decide(0.05, 8000, 0.02, 50).startswith("large decline, not significant")
    assert window.decide(0.05, 8000, 0.08, 8000).startswith("significant improvement")
    assert window.decide(0.05, 8000, 0.0, 0).startswith("undecidable")
    assert window.min_detectable_lift(0.05, 8000, 0) is None
    assert window.min_detectable_lift(0.05, 8000, 8000) == pytest.approx(0.14, abs=0.01)


def test_window_never_records_a_baseline_by_itself(tmp_path):
    baselines = tmp_path / "b.json"
    args = ["window", "--installs", "100", "--paid", "5", "--baseline-file", str(baselines), "--json"]
    runner = CliRunner()
    assert runner.invoke(app, args).exit_code == 1 and not baselines.exists()
    assert runner.invoke(app, [*args, "--set-baseline"]).exit_code == 0
    result = runner.invoke(app, args)
    assert json.loads(result.stdout)["relative_delta_pct"] == 0.0

    baselines.write_text("{broken", encoding="utf-8")
    assert runner.invoke(app, [*args, "--set-baseline"]).exit_code == 1
    assert baselines.read_text(encoding="utf-8") == "{broken"
