"""XLSX emitter — build it, then read it back with openpyxl, the parser every Excel tool uses.

The read-back is the test that matters: a workbook openpyxl can reopen with its charts,
breaks and properties intact is a workbook Excel opens without a repair dialog. Two
assertions carry the M2 claim specifically — **a number stays a number** (Word has to
print ``1,204``; a cell must still be summable) and **the chart is native chart XML**,
not a pasted picture.
"""

from __future__ import annotations

import zipfile

import pytest

pytestmark = pytest.mark.unit

pytest.importorskip("xlsxwriter", reason="XlsxWriter not installed (pip install XlsxWriter)")
openpyxl = pytest.importorskip("openpyxl", reason="openpyxl not installed (pip install openpyxl)")


def _build(spec, out, *, strict=False, tokens=None):
    from navig_deliverables.render import build

    return build(spec, out, strict=strict, tokens=tokens)


def _row_with(ws, needle: str) -> int:
    for row in range(1, ws.max_row + 1):
        values = [ws.cell(row, col).value for col in range(1, ws.max_column + 1)]
        if any(isinstance(v, str) and needle in v for v in values):
            return row
    raise AssertionError(f"no row containing {needle!r} in {ws.title}")


def _cells_containing(ws, needle: str) -> list[str]:
    out = []
    for row in ws.iter_rows():
        for cell in row:
            if isinstance(cell.value, str) and needle in cell.value:
                out.append(cell.value)
    return out


class TestBuild:
    def test_writes_a_workbook_excel_tools_can_reopen(self, spec, out_xlsx, tokens):
        result = _build(spec, out_xlsx, tokens=tokens)

        assert out_xlsx.is_file() and out_xlsx.stat().st_size > 2000
        assert result.kind == "xlsx"
        assert result.blocks == len(spec.blocks)
        assert result.meta["emitter"] == "xlsxwriter"

        with zipfile.ZipFile(out_xlsx) as archive:
            names = archive.namelist()
            assert "xl/workbook.xml" in names
            assert "xl/charts/chart1.xml" in names, "the chart must be real chart XML"

        workbook = openpyxl.load_workbook(str(out_xlsx))
        assert "Report" in workbook.sheetnames

    def test_title_and_subtitle_survive(self, spec, out_xlsx, tokens):
        _build(spec, out_xlsx, tokens=tokens)
        sheet = openpyxl.load_workbook(str(out_xlsx))["Report"]

        # prose is merged across B..I, so the value lives at the top-left of the merge
        assert sheet.cell(1, 2).value == "Retention Plan"
        assert sheet.cell(2, 2).value == "30-60-90 days for the paid tier"
        meta = sheet.cell(3, 2).value or ""
        assert "NAVIG Operator" in meta and "2026-10-16" in meta

    def test_the_table_has_a_header_and_a_number_that_stays_a_number(
        self, spec, out_xlsx, tokens
    ):
        _build(spec, out_xlsx, tokens=tokens)
        sheet = openpyxl.load_workbook(str(out_xlsx))["Report"]

        header = _row_with(sheet, "Cohort")
        assert [sheet.cell(header, col).value for col in (2, 3, 4)] == [
            "Cohort",
            "Users",
            "Retained",
        ]
        assert sheet.cell(header, 2).font.bold is True

        value = sheet.cell(header + 1, 3)
        # 1204 arrives as an int and must be grouped — but Excel must still SUM it,
        # so the cell holds the number with a format, not the string "1,204"
        assert value.value == 1204
        assert isinstance(value.value, (int, float))
        assert value.number_format == "#,##0"
        # "61.2%" is a STRING in the spec — it passes through untouched
        assert sheet.cell(header + 1, 4).value == "61.2%"

    def test_the_chart_is_native_not_a_picture(self, spec, out_xlsx, tokens):
        _build(spec, out_xlsx, tokens=tokens)
        workbook = openpyxl.load_workbook(str(out_xlsx))
        sheet = workbook["Report"]

        assert len(sheet._charts) >= 1, "the chart must be chart XML, editable in Excel"
        assert sheet._images == [], "a raster would be a picture of a spreadsheet"
        # the series are fed from a hidden helper sheet, not from the report rows
        hidden = [n for n in workbook.sheetnames if n.startswith("__data")]
        assert hidden, "the chart needs its helper data somewhere"
        assert workbook[hidden[0]].sheet_state == "hidden"

    def test_page_break_blocks_become_row_breaks(self, spec, out_xlsx, tokens):
        _build(spec, out_xlsx, tokens=tokens)
        sheet = openpyxl.load_workbook(str(out_xlsx))["Report"]
        assert len(getattr(sheet.row_breaks, "brk", [])) >= 1

    def test_workbook_properties_carry_title_and_provenance(self, spec, out_xlsx, tokens):
        _build(spec, out_xlsx, tokens=tokens)
        props = openpyxl.load_workbook(str(out_xlsx)).properties

        assert props.title == "Retention Plan"
        assert props.creator == "NAVIG Operator"
        assert "template navig" in (props.description or "")

    def test_printed_footer_carries_the_provenance_line(self, spec, out_xlsx, tokens):
        _build(spec, out_xlsx, tokens=tokens)
        sheet = openpyxl.load_workbook(str(out_xlsx))["Report"]

        footer = sheet.oddFooter
        assert footer.left and "template navig" in (footer.left.text or "")
        assert footer.right is not None, "the page number rides the right side (&P / &N)"

    def test_sources_section_lists_the_citation(self, spec, out_xlsx, tokens):
        _build(spec, out_xlsx, tokens=tokens)
        sheet = openpyxl.load_workbook(str(out_xlsx))["Report"]

        assert _cells_containing(sheet, "Sources"), "the Sources heading must exist"
        assert _cells_containing(sheet, "docs/analytics/retention.csv"), "citation missing"


class TestHonesty:
    def test_an_uncited_figure_warns_and_marks_the_workbook(self, spec_dict, out_xlsx, tokens):
        spec_dict["blocks"][4].pop("evidence")
        from navig_deliverables import ReportSpec

        result = _build(ReportSpec.from_dict(spec_dict), out_xlsx, tokens=tokens)
        assert result.unverified == 1
        assert result.warnings

        workbook = openpyxl.load_workbook(str(out_xlsx))
        assert _cells_containing(workbook["Report"], "unverified"), "the warning row must render"
        assert "1 unverified figure block" in (workbook.properties.description or "")

    def test_strict_mode_refuses_before_writing(self, spec_dict, out_xlsx, tokens):
        from navig_deliverables import DeliverableError, ReportSpec

        spec_dict["blocks"][4].pop("evidence")
        with pytest.raises(DeliverableError, match="--strict"):
            _build(ReportSpec.from_dict(spec_dict), out_xlsx, strict=True, tokens=tokens)
        assert not out_xlsx.exists(), "a refused build must not leave a half file behind"


class TestFailures:
    def test_a_missing_image_names_the_path_and_leaves_nothing_behind(
        self, spec_dict, out_xlsx, tokens
    ):
        from navig_deliverables import DeliverableError, ReportSpec

        spec_dict["blocks"].append({"type": "image", "path": "nope/missing.png"})
        with pytest.raises(DeliverableError, match="image not found"):
            _build(ReportSpec.from_dict(spec_dict), out_xlsx, tokens=tokens)
        assert not out_xlsx.exists(), "a failed build must not leave a workbook behind"
        assert not list(out_xlsx.parent.glob("*.part")), "nor a temporary part file"

    def test_an_invalid_spec_is_refused_with_reasons(self, spec_dict, out_xlsx, tokens):
        from navig_deliverables import DeliverableError, ReportSpec

        spec_dict["blocks"] = [{"type": "table", "columns": ["a", "b"], "rows": [[1]]}]
        with pytest.raises(DeliverableError, match="not renderable"):
            _build(ReportSpec.from_dict(spec_dict), out_xlsx, tokens=tokens)


class TestDispatch:
    def test_the_suffix_selects_the_emitter_and_the_doctor_reports_it_ready(self):
        from navig_deliverables.render import available, emitter_for

        assert emitter_for("report.xlsx") == "xlsx"
        ok, requirement = available()["xlsx"]
        assert requirement == "XlsxWriter>=3.2"
        assert ok is True, "the engine is importorskip-gated above, so doctor must agree"

    def test_unknown_suffix_lists_the_supported_formats(self, spec, tmp_path, tokens):
        from navig_deliverables import DeliverableError
        from navig_deliverables.render import build

        with pytest.raises(DeliverableError, match=r"must be one of"):
            build(spec, tmp_path / "report.pdf", tokens=tokens)


def test_a_table_wider_than_the_layout_keeps_every_cell(out_xlsx, tokens):
    from navig_deliverables.spec import ReportSpec

    columns = [f"col{n}" for n in range(11)]
    spec = ReportSpec.from_dict({
        "meta": {"title": "Wide"},
        "blocks": [{"type": "table", "columns": columns,
                    "rows": [[f"v{n}" for n in range(11)]]}] * 2,
    })
    _build(spec, out_xlsx, tokens=tokens)
    sheet = openpyxl.load_workbook(str(out_xlsx))["Report"]

    header = _row_with(sheet, "col0")
    assert [sheet.cell(header + 1, 2 + n).value for n in range(11)] == [f"v{n}" for n in range(11)]
