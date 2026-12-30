"""The monthly ritual: a document about your own month, composed from a bundle, inventing nothing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig_deliverables import DeliverableError
from navig_deliverables.recap import build_recap_spec

pytestmark = pytest.mark.unit

EXAMPLE = Path(__file__).resolve().parents[1] / "navig_deliverables" / "examples" / "recap-metrics.json"


@pytest.fixture()
def bundle() -> dict:
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


class TestComposition:
    def test_a_full_bundle_composes_and_validates(self, bundle):
        spec = build_recap_spec(bundle)
        assert spec.validate() == []
        assert spec.title == "Operator Ledger — October 2026"

    def test_every_figure_cites_the_bundle(self, bundle):
        spec = build_recap_spec(bundle)
        # the recap must not ship unsourced numbers: the bundle IS the source
        assert spec.unverified() == [], spec.unverified()

    def test_the_summary_only_states_numbers_it_has(self, bundle):
        text = build_recap_spec(bundle).blocks[1].text
        assert "48 agent sessions" in text
        assert "1,204" not in text  # raw ints are formatted at render time, not in prose
        assert "1204 commands" in text
        assert "$41.20" in text

    def test_the_spend_table_totals_the_providers(self, bundle):
        spec = build_recap_spec(bundle)
        table = next(b for b in spec.blocks if b.type == "table" and b.columns == ["Provider", "USD"])
        assert table.rows[-1] == ["Total", 41.2]
        assert table.columns == ["Provider", "USD"]

    def test_the_no_meter_promise_is_in_the_document(self, bundle):
        spec = build_recap_spec(bundle)
        callouts = [b for b in spec.blocks if b.type == "callout"]
        assert any("Nothing here expires" in b.text or "nothing depends on a grant" in b.text
                   for b in callouts)
        assert any("NAVIG takes no cut" in b.text for b in spec.blocks if b.type == "paragraph")


class TestForgiving:
    def test_a_minimal_bundle_still_composes(self):
        spec = build_recap_spec({"month": "2026-09"})
        assert spec.validate() == []
        assert "Nothing was recorded" in spec.blocks[1].text

    def test_missing_spend_skips_the_section(self, bundle):
        bundle.pop("spend")
        spec = build_recap_spec(bundle)
        assert not any(
            b.type == "table" and b.columns == ["Provider", "USD"] for b in spec.blocks
        )
        assert spec.validate() == []

    def test_missing_weekly_skips_the_chart(self, bundle):
        bundle.pop("weekly")
        spec = build_recap_spec(bundle)
        assert not any(b.type == "chart" for b in spec.blocks)

    def test_a_bad_month_is_refused(self):
        with pytest.raises(DeliverableError, match="month must look like"):
            build_recap_spec({"month": "October"})

    def test_a_missing_month_is_refused(self):
        with pytest.raises(DeliverableError, match="needs `month`"):
            build_recap_spec({"counts": {"commits": 1}})


class TestRender:
    def test_the_recap_builds_a_docx(self, bundle, tmp_path):
        pytest.importorskip("docx")
        docx = pytest.importorskip("docx")
        from navig_deliverables.render import build

        out = tmp_path / "ledger.docx"
        result = build(build_recap_spec(bundle), out)
        assert out.is_file() and result.blocks > 6

        text = "\n".join(p.text for p in docx.Document(str(out)).paragraphs)
        assert "Operator Ledger" in text
        assert "What it cost" in text
        assert "What is at risk" in text

    def test_the_recap_builds_a_pptx(self, bundle, tmp_path):
        pptx = pytest.importorskip("pptx")
        from navig_deliverables.render import build

        out = tmp_path / "ledger.pptx"
        result = build(build_recap_spec(bundle), out)
        deck = pptx.Presentation(str(out))
        assert result.meta["slides"] == len(deck.slides)
        assert len(deck.slides) >= 5


class TestCli:
    def test_example_prints_a_bundle(self):
        typer_testing = pytest.importorskip("typer.testing")
        from navig_deliverables.commands.deliverable import app

        result = typer_testing.CliRunner().invoke(app, ["recap", "--example"])
        assert result.exit_code == 0
        assert json.loads(result.output)["month"] == "2026-10"

    def test_builds_from_a_bundle_file(self, tmp_path):
        pytest.importorskip("docx")
        typer_testing = pytest.importorskip("typer.testing")
        from navig_deliverables.commands.deliverable import app

        metrics = tmp_path / "m.json"
        metrics.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
        out = tmp_path / "ledger.docx"

        result = typer_testing.CliRunner().invoke(
            app, ["recap", "--metrics", str(metrics), "-o", str(out)]
        )
        assert result.exit_code == 0, result.output
        assert out.is_file()
        assert "Operator Ledger" in result.output

    def test_a_missing_bundle_exits_1(self, tmp_path):
        typer_testing = pytest.importorskip("typer.testing")
        from navig_deliverables.commands.deliverable import app

        result = typer_testing.CliRunner().invoke(
            app, ["recap", "--metrics", str(tmp_path / "nope.json")]
        )
        assert result.exit_code == 1
        assert "not found" in result.output
