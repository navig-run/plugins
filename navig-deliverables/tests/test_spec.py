"""The spec contract: validation, the evidence rule, formatting, tokens."""

from __future__ import annotations

import pytest

from navig_deliverables import DeliverableError, ReportSpec, load_tokens
from navig_deliverables.render._common import fmt_cell, fmt_number, strict_gate

pytestmark = pytest.mark.unit


class TestParsing:
    def test_a_full_spec_parses_and_validates(self, spec):
        assert spec.validate() == []
        assert spec.title == "Retention Plan"
        assert len(spec.blocks) == 12, [b.type for b in spec.blocks]

    def test_unknown_block_type_names_the_type(self):
        with pytest.raises(DeliverableError, match="unknown block type 'sparkle'"):
            ReportSpec.from_dict({"meta": {"title": "x"}, "blocks": [{"type": "sparkle"}]})

    def test_block_index_is_reported_not_the_payload(self):
        with pytest.raises(DeliverableError, match=r"block 2: unknown block type"):
            ReportSpec.from_dict(
                {
                    "meta": {"title": "x"},
                    "blocks": [{"type": "paragraph", "text": "ok"}, {"type": "nope"}],
                }
            )

    def test_evidence_accepts_a_bare_string(self):
        spec = ReportSpec.from_dict(
            {
                "meta": {"title": "x"},
                "blocks": [
                    {
                        "type": "table",
                        "columns": ["a"],
                        "rows": [[1]],
                        "evidence": ["docs/x.csv"],
                    }
                ],
            }
        )
        assert spec.blocks[0].evidence[0].kind == "file"
        assert spec.blocks[0].evidence[0].ref == "docs/x.csv"

    def test_evidence_kind_is_validated(self):
        with pytest.raises(DeliverableError, match="unknown evidence kind"):
            ReportSpec.from_dict(
                {
                    "meta": {"title": "x"},
                    "blocks": [
                        {"type": "paragraph", "text": "p", "evidence": [{"kind": "vibes", "ref": "x"}]}
                    ],
                }
            )


class TestValidation:
    def test_title_is_required(self):
        problems = ReportSpec.from_dict({"blocks": [{"type": "paragraph", "text": "p"}]}).validate()
        assert any("meta.title is empty" in p for p in problems)

    def test_empty_document_is_a_problem(self):
        problems = ReportSpec.from_dict({"meta": {"title": "x"}}).validate()
        assert any("blocks is empty" in p for p in problems)

    def test_table_row_width_mismatch_is_caught(self):
        spec = ReportSpec.from_dict(
            {
                "meta": {"title": "x"},
                "blocks": [
                    {"type": "table", "columns": ["a", "b"], "rows": [[1]]},
                ],
            }
        )
        problems = spec.validate()
        assert any("row 1 has 1 cells, expected 2" in p for p in problems)

    def test_chart_series_must_match_labels(self):
        spec = ReportSpec.from_dict(
            {
                "meta": {"title": "x"},
                "blocks": [
                    {
                        "type": "chart",
                        "labels": ["a", "b"],
                        "series": [{"name": "s", "values": [1]}],
                    }
                ],
            }
        )
        problems = spec.validate()
        assert any("1 values for 2 labels" in p for p in problems)

    def test_heading_level_range(self):
        spec = ReportSpec.from_dict(
            {"meta": {"title": "x"}, "blocks": [{"type": "heading", "level": 7, "text": "deep"}]}
        )
        assert any("out of range" in p for p in spec.validate())


class TestEvidenceRule:
    def test_numeric_blocks_without_evidence_are_named(self, spec):
        unverified = spec.unverified()
        assert unverified == [], unverified

    def test_an_uncited_table_is_unverified(self, spec_dict):
        spec_dict["blocks"][4].pop("evidence")
        spec = ReportSpec.from_dict(spec_dict)
        assert 5 in spec.unverified()

    def test_strict_mode_refuses_and_names_the_blocks(self, spec_dict):
        spec_dict["blocks"][4].pop("evidence")
        spec = ReportSpec.from_dict(spec_dict)
        with pytest.raises(DeliverableError, match=r"--strict: 1 block"):
            strict_gate(spec, strict=True)

    def test_non_strict_mode_warns_instead(self, spec_dict):
        spec_dict["blocks"][4].pop("evidence")
        spec = ReportSpec.from_dict(spec_dict)
        warnings = strict_gate(spec, strict=False)
        assert warnings and "no evidence" in warnings[0]

    def test_sources_are_deduped_in_document_order(self, spec_dict):
        from navig_deliverables.render import sources

        # the table and the chart cite the SAME source; it must collapse to one line
        spec_dict["blocks"][5]["evidence"] = [
            {"kind": "file", "ref": "docs/analytics/retention.csv", "locator": "8-14"}
        ]
        cited = sources(ReportSpec.from_dict(spec_dict).blocks)
        assert len(cited) == 1, cited
        assert cited[0][0] == 5, "the first citing block number is kept"


class TestFormatting:
    def test_integers_group_and_floats_keep_one_decimal(self):
        assert fmt_number(1204) == "1,204"
        assert fmt_number(1204.0) == "1,204"
        assert fmt_number(61.24) == "61.2"

    def test_locale_decimal_marks(self):
        assert fmt_number(61.2, "de") == "61,2"
        assert fmt_number(1204, "de") == "1.204"

    def test_strings_pass_through_and_none_is_empty(self):
        assert fmt_cell("61.2%") == "61.2%"
        assert fmt_cell(None) == ""
        assert fmt_cell(1204) == "1,204"


class TestTokens:
    def test_builtin_template_loads(self, tokens):
        assert tokens.id == "navig"
        assert tokens.color("accent").lower() == "2cb9b0"
        assert tokens.font("mono")
        assert tokens.size("body") > 0

    def test_unknown_template_lists_what_exists(self):
        with pytest.raises(DeliverableError, match="available: navig"):
            load_tokens("does-not-exist")

    def test_a_direct_path_is_accepted(self, tmp_path):
        path = tmp_path / "brand.json"
        path.write_text('{"id": "acme", "colors": {"accent": "#123456"}}', encoding="utf-8")
        assert load_tokens(path).color("accent") == "123456"

    def test_list_templates_finds_the_builtin(self):
        from navig_deliverables import list_templates

        ids = [t.id for t in list_templates()]
        assert "navig" in ids
