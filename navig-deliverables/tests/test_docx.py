"""DOCX emitter — build it, then read it back with the same engine Word would use.

The read-back is the test that matters: a .docx that python-docx can reopen is a .docx Word
will not offer to "repair". Everything else here asserts content survived the round trip.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

docx = pytest.importorskip("docx", reason="python-docx not installed (pip install python-docx)")


def _build(spec, out, *, strict=False, tokens=None):
    from navig_deliverables.render import build

    return build(spec, out, strict=strict, tokens=tokens)


class TestBuild:
    def test_writes_a_file_word_can_reopen(self, spec, out_docx, tokens):
        result = _build(spec, out_docx, tokens=tokens)

        assert out_docx.is_file() and out_docx.stat().st_size > 5000
        assert result.kind == "docx"
        assert result.blocks == len(spec.blocks)

        reopened = docx.Document(str(out_docx))
        assert len(reopened.paragraphs) > 10

    def test_title_and_subtitle_survive(self, spec, out_docx, tokens):
        _build(spec, out_docx, tokens=tokens)
        text = "\n".join(p.text for p in docx.Document(str(out_docx)).paragraphs)
        assert "Retention Plan" in text
        assert "30-60-90 days" in text
        assert "NAVIG Operator" in text

    def test_the_table_has_a_header_and_formatted_numbers(self, spec, out_docx, tokens):
        _build(spec, out_docx, tokens=tokens)
        document = docx.Document(str(out_docx))
        assert len(document.tables) == 1
        table = document.tables[0]
        assert [c.text for c in table.rows[0].cells] == ["Cohort", "Users", "Retained"]
        # 1204 arrives as an int and must be grouped, not printed raw
        assert table.rows[1].cells[1].text == "1,204"
        assert table.rows[1].cells[2].text == "61.2%"

    def test_chart_becomes_an_embedded_image(self, spec, out_docx, tokens):
        pytest.importorskip("PIL", reason="charts need Pillow")
        _build(spec, out_docx, tokens=tokens)
        # one chart + the native table is not an image; the chart is
        assert len(docx.Document(str(out_docx)).inline_shapes) == 1

    def test_footer_carries_provenance_and_a_page_field(self, spec, out_docx, tokens):
        _build(spec, out_docx, tokens=tokens)
        document = docx.Document(str(out_docx))
        footer = document.sections[0].footer.paragraphs[0]
        assert "template navig" in footer.text
        assert "cited" in footer.text
        xml = footer._p.xml
        assert "PAGE" in xml, "the page number must be a field, not a typed digit"

    def test_sources_section_lists_the_citation(self, spec, out_docx, tokens):
        _build(spec, out_docx, tokens=tokens)
        text = "\n".join(p.text for p in docx.Document(str(out_docx)).paragraphs)
        assert "Sources" in text
        assert "docs/analytics/retention.csv:8-14" in text

    def test_core_properties_are_set(self, spec, out_docx, tokens):
        _build(spec, out_docx, tokens=tokens)
        props = docx.Document(str(out_docx)).core_properties
        assert props.title == "Retention Plan"
        assert props.author == "NAVIG Operator"


class TestHonesty:
    def test_an_uncited_figure_warns_and_marks_the_document(self, spec_dict, out_docx, tokens):
        spec_dict["blocks"][4].pop("evidence")
        from navig_deliverables import ReportSpec

        result = _build(ReportSpec.from_dict(spec_dict), out_docx, tokens=tokens)
        assert result.unverified == 1
        assert result.warnings

        document = docx.Document(str(out_docx))
        text = "\n".join(p.text for p in document.paragraphs)
        assert "unverified" in text.lower()
        assert "1 unverified figure block" in document.sections[0].footer.paragraphs[0].text

    def test_strict_mode_refuses_before_writing(self, spec_dict, out_docx, tokens):
        from navig_deliverables import DeliverableError, ReportSpec

        spec_dict["blocks"][4].pop("evidence")
        with pytest.raises(DeliverableError, match="--strict"):
            _build(ReportSpec.from_dict(spec_dict), out_docx, strict=True, tokens=tokens)
        assert not out_docx.exists(), "a refused build must not leave a half file behind"


class TestFailures:
    def test_a_missing_image_names_the_path(self, spec_dict, out_docx, tokens):
        from navig_deliverables import DeliverableError, ReportSpec

        spec_dict["blocks"].append({"type": "image", "path": "nope/missing.png"})
        with pytest.raises(DeliverableError, match="image not found"):
            _build(ReportSpec.from_dict(spec_dict), out_docx, tokens=tokens)

    def test_an_invalid_spec_is_refused_with_reasons(self, spec_dict, out_docx, tokens):
        from navig_deliverables import DeliverableError, ReportSpec

        spec_dict["blocks"] = [{"type": "table", "columns": ["a", "b"], "rows": [[1]]}]
        with pytest.raises(DeliverableError, match="not renderable"):
            _build(ReportSpec.from_dict(spec_dict), out_docx, tokens=tokens)


class TestDispatch:
    def test_unknown_suffix_lists_the_supported_formats(self, spec, tmp_path, tokens):
        from navig_deliverables import DeliverableError
        from navig_deliverables.render import build

        with pytest.raises(DeliverableError, match=r"must be one of"):
            build(spec, tmp_path / "report.pdf", tokens=tokens)

    # `.xlsx` used to refuse here with "M2 — planned, not built". It is built now:
    # tests/test_xlsx.py owns that assertion, including that the file it refuses to
    # leave behind on failure.
