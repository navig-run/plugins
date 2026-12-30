"""PPTX emitter — native charts, deterministic pagination, evidence in the speaker notes.

The three things worth locking down: a 16:9 canvas, a chart that is real chart XML (editable,
not a picture), and pagination that breaks before content runs off the slide.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

pptx = pytest.importorskip("pptx", reason="python-pptx not installed (pip install python-pptx)")


def _build(spec, out, *, strict=False, tokens=None):
    from navig_deliverables.render import build

    return build(spec, out, strict=strict, tokens=tokens)


def _shapes(deck):  # noqa: ANN001
    return [shape for slide in deck.slides for shape in slide.shapes]


class TestBuild:
    def test_is_sixteen_by_nine(self, spec, out_pptx, tokens):
        _build(spec, out_pptx, tokens=tokens)
        deck = pptx.Presentation(str(out_pptx))
        assert round(deck.slide_width.inches, 2) == 13.33
        assert round(deck.slide_height.inches, 2) == 7.5

    def test_pages_the_document(self, spec, out_pptx, tokens):
        result = _build(spec, out_pptx, tokens=tokens)
        deck = pptx.Presentation(str(out_pptx))
        # cover + at least three content slides + sources
        assert len(deck.slides) >= 4
        assert result.meta.get("slides") == len(deck.slides)

    def test_the_chart_is_native_not_a_picture(self, spec, out_pptx, tokens):
        _build(spec, out_pptx, tokens=tokens)
        charts = [s for s in _shapes(pptx.Presentation(str(out_pptx))) if s.has_chart]
        assert len(charts) == 1, "one chart block must produce one chart shape"
        chart = charts[0].chart
        series = list(chart.plots[0].series)
        assert [s.name for s in series] == ["Retained", "Target"]
        assert [v for v in series[0].values] == [61.2, 64.9]
        assert chart.has_title

    def test_the_table_keeps_its_header(self, spec, out_pptx, tokens):
        _build(spec, out_pptx, tokens=tokens)
        tables = [s for s in _shapes(pptx.Presentation(str(out_pptx))) if s.has_table]
        assert len(tables) == 1
        table = tables[0].table
        assert [table.cell(0, c).text for c in range(3)] == ["Cohort", "Users", "Retained"]
        assert table.cell(1, 1).text == "1,204"

    def test_evidence_reaches_the_speaker_notes(self, spec, out_pptx, tokens):
        _build(spec, out_pptx, tokens=tokens)
        deck = pptx.Presentation(str(out_pptx))
        notes = "\n".join(
            slide.notes_slide.notes_text_frame.text
            for slide in deck.slides
            if slide.has_notes_slide
        )
        assert "docs/analytics/retention.csv:8-14" in notes

    def test_every_slide_carries_the_footer(self, spec, out_pptx, tokens):
        _build(spec, out_pptx, tokens=tokens)
        deck = pptx.Presentation(str(out_pptx))
        for index, slide in enumerate(deck.slides, start=1):
            texts = " ".join(
                shape.text_frame.text
                for shape in slide.shapes
                if shape.has_text_frame
            )
            assert "template navig" in texts, f"slide {index} has no provenance footer"
            assert str(index) in texts, f"slide {index} has no slide number"

    def test_sources_slide_lists_the_citation(self, spec, out_pptx, tokens):
        _build(spec, out_pptx, tokens=tokens)
        deck = pptx.Presentation(str(out_pptx))
        last = " ".join(
            shape.text_frame.text for shape in deck.slides[-1].shapes if shape.has_text_frame
        )
        assert "Sources" in last
        assert "retention.csv" in last


class TestPagination:
    def test_long_bullet_lists_break_onto_continuation_slides(self, spec_dict, out_pptx, tokens):
        from navig_deliverables import ReportSpec

        spec_dict["blocks"] = [
            {"type": "heading", "level": 1, "text": "A long list"},
            {
                "type": "bullets",
                "items": [f"Point {i}: " + "detail " * 22 for i in range(24)],
            },
        ]
        result = _build(ReportSpec.from_dict(spec_dict), out_pptx, tokens=tokens)
        assert result.meta["slides"] >= 3, "24 long bullets cannot fit on one slide"

        deck = pptx.Presentation(str(out_pptx))
        titles = " ".join(
            shape.text_frame.text for shape in deck.slides[-1].shapes if shape.has_text_frame
        )
        assert "(cont.)" in titles, "a continuation slide must say so"

    def test_a_page_break_starts_a_new_slide(self, spec_dict, out_pptx, tokens):
        from navig_deliverables import ReportSpec

        spec_dict["blocks"] = [
            {"type": "heading", "level": 1, "text": "One"},
            {"type": "paragraph", "text": "first"},
            {"type": "page_break"},
            {"type": "paragraph", "text": "second"},
        ]
        before = _build(ReportSpec.from_dict(spec_dict), out_pptx, tokens=tokens)
        spec_dict["blocks"].pop(2)
        after = _build(ReportSpec.from_dict(spec_dict), out_pptx.with_name("b.pptx"), tokens=tokens)
        assert before.meta["slides"] > after.meta["slides"]


class TestHonesty:
    def test_an_uncited_figure_gets_its_own_warning_slide(self, spec_dict, out_pptx, tokens):
        from navig_deliverables import ReportSpec

        spec_dict["blocks"][4].pop("evidence")
        spec = ReportSpec.from_dict(spec_dict)
        result = _build(spec, out_pptx, tokens=tokens)
        assert result.unverified == 1

        deck = pptx.Presentation(str(out_pptx))
        texts = " ".join(
            shape.text_frame.text for shape in _shapes(deck) if shape.has_text_frame
        )
        assert "Unverified figures" in texts
        assert "no cited source" in texts

    def test_strict_refuses_before_writing(self, spec_dict, out_pptx, tokens):
        from navig_deliverables import DeliverableError, ReportSpec

        spec_dict["blocks"][4].pop("evidence")
        with pytest.raises(DeliverableError, match="--strict"):
            _build(ReportSpec.from_dict(spec_dict), out_pptx, strict=True, tokens=tokens)
        assert not out_pptx.exists()
