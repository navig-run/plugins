"""The daily cap on paid image calls (tools/spend_guard.py) and its wiring into ImageGenerator.

Regression for 2026-12-05: a script drove ImageGenerator.edit(provider=gemini_pro) in a
parallel loop and spent the whole Gemini prepay balance with nothing reporting a cost.
"""

from __future__ import annotations

import asyncio

import pytest

from navig_generate.tools import image_generation as ig
from navig_generate.tools import spend_guard as sg


def _gen(monkeypatch, provider=ig.ImageProvider.GEMINI_PRO):
    cfg = ig.ImageGenerationConfig()
    cfg.provider = provider
    cfg.save_locally = False
    g = ig.ImageGenerator(cfg)
    calls = []

    async def fake_gemini(prompt, prov, n, reference_images=None, size=None):
        calls.append(prompt)
        return [ig.GeneratedImage(prompt=prompt, revised_prompt=None, provider=prov, size="1024x1024",
                                  b64_data="AA==", model="m")]

    monkeypatch.setattr(g, "_generate_gemini", fake_gemini)
    return g, calls


def test_reserve_books_and_refund_gives_back(monkeypatch):
    row = sg.reserve("gemini_pro", 2)
    assert row["usd"] == pytest.approx(0.28)
    assert sg.spent_today() == pytest.approx(0.28)
    sg.refund(row)
    assert sg.spent_today() == pytest.approx(0.0)
    assert sg.reserve("local") is None  # not billed per image: no row, no cap


def test_cap_refuses_before_anything_is_sent(monkeypatch):
    monkeypatch.setenv(sg.BUDGET_ENV, "0.30")
    g, calls = _gen(monkeypatch)
    asyncio.run(g.edit(__file__, "one", provider=ig.ImageProvider.GEMINI_PRO))
    asyncio.run(g.edit(__file__, "two", provider=ig.ImageProvider.GEMINI_PRO))
    with pytest.raises(sg.SpendCapError, match="Daily image budget reached"):
        asyncio.run(g.edit(__file__, "three", provider=ig.ImageProvider.GEMINI_PRO))
    assert calls == ["one", "two"]  # the third was never sent
    assert sg.spent_today() == pytest.approx(0.28)


def test_parallel_batch_stops_at_the_cap(monkeypatch):
    # The 12-05 shape: a gather() of edits. The cap must hold across concurrent calls.
    monkeypatch.setenv(sg.BUDGET_ENV, "1.00")
    g, calls = _gen(monkeypatch)

    async def batch():
        return await asyncio.gather(*(g.edit(__file__, f"pose {i}", provider=ig.ImageProvider.GEMINI_PRO)
                                      for i in range(20)), return_exceptions=True)

    results = asyncio.run(batch())
    refused = [r for r in results if isinstance(r, sg.SpendCapError)]
    assert len(calls) == 7 and len(refused) == 13  # 7 x $0.14 = $0.98 <= $1.00
    assert sg.spent_today() <= 1.00


def test_a_failed_call_is_refunded(monkeypatch):
    g, _ = _gen(monkeypatch)

    async def boom(*a, **k):
        raise RuntimeError("402 depleted")

    monkeypatch.setattr(g, "_generate_gemini", boom)
    with pytest.raises(RuntimeError):
        asyncio.run(g.generate("x", provider=ig.ImageProvider.GEMINI_PRO))
    assert sg.spent_today() == pytest.approx(0.0)


def test_generate_books_every_image_of_n(monkeypatch):
    g, _ = _gen(monkeypatch)
    asyncio.run(g.generate("x", provider=ig.ImageProvider.GEMINI_PRO, n=3))
    assert sg.spent_today() == pytest.approx(0.42)


@pytest.mark.parametrize("raw,expected", [("0", None), ("-1", None), ("25", 25.0),
                                          ("lots", sg.DEFAULT_DAILY_BUDGET_USD)])
def test_budget_parsing(monkeypatch, raw, expected):
    monkeypatch.setenv(sg.BUDGET_ENV, raw)
    assert sg.daily_budget() == expected


def test_no_cap_still_records(monkeypatch):
    monkeypatch.setenv(sg.BUDGET_ENV, "0")
    for _ in range(100):
        sg.reserve("gemini_pro")
    assert sg.spent_today() == pytest.approx(14.0)


def test_kontext_max_is_priced_from_its_model():
    assert sg.price("kontext", "black-forest-labs/flux-kontext-max") == sg.KONTEXT_MAX_PRICE
    assert sg.price("kontext", None) == sg.PRICES["kontext"]
    assert sg.price("some-new-provider") > 0  # an unknown paid provider is never free


def test_ledger_lives_in_the_isolated_data_dir(tmp_path):
    # The autouse conftest fixture points NAVIG_DATA_DIR at a temp dir: tests never touch
    # the operator's real ledger or media library.
    import os

    assert str(sg.ledger_path()).startswith(os.environ["NAVIG_DATA_DIR"])


def test_cli_spend_shows_today_against_the_cap(monkeypatch):
    from typer.testing import CliRunner

    from navig_generate.commands.generate import generate_app

    monkeypatch.setenv(sg.BUDGET_ENV, "10")
    sg.reserve("gemini_pro", 3)
    res = CliRunner().invoke(generate_app, ["spend", "--json"])
    assert res.exit_code == 0, res.output
    import json

    data = json.loads(res.output)
    assert data["budget_usd"] == 10.0 and data["spent_today_usd"] == pytest.approx(0.42)
    assert data["days"][0]["provider"] == "gemini_pro" and data["days"][0]["images"] == 3
    res = CliRunner().invoke(generate_app, ["spend"])
    assert res.exit_code == 0 and "gemini_pro" in res.output and "of $10.00/day" in res.output
