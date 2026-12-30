"""Shared fixtures: one document, every emitter reads it.

The point of the plugin is that all emitters agree about a document, so the tests build ONE
spec and assert against it twice. Two fixtures with two specs would let the emitters drift while
the suite stayed green.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_PLUGIN = Path(__file__).resolve().parents[1]
if str(_PLUGIN) not in sys.path:
    sys.path.insert(0, str(_PLUGIN))


SPEC: dict = {
    "meta": {
        "title": "Retention Plan",
        "subtitle": "30-60-90 days for the paid tier",
        "author": "NAVIG Operator",
        "date": "2026-10-16",
        "locale": "en",
    },
    "template": "navig",
    "blocks": [
        {"type": "heading", "level": 1, "text": "Where we are"},
        {
            "type": "paragraph",
            "text": "Churn concentrates in the first thirty days. The plan is ordered by "
                    "leverage, not by effort.",
        },
        {
            "type": "bullets",
            "items": ["Activation is measured end to end.", "Tickets are a product signal."],
        },
        {"type": "heading", "level": 2, "text": "The numbers"},
        {
            "type": "table",
            "columns": ["Cohort", "Users", "Retained"],
            "rows": [
                ["2026-07", 1204, "61.2%"],
                ["2026-08", 1388, "64.9%"],
            ],
            "caption": "Retention by cohort",
            "evidence": [
                {"kind": "file", "ref": "docs/analytics/retention.csv", "locator": "8-14"}
            ],
        },
        {
            "type": "chart",
            "kind": "column",
            "title": "Retained after 30 days (%)",
            "labels": ["Jul", "Aug"],
            "series": [
                {"name": "Retained", "values": [61.2, 64.9]},
                {"name": "Target", "values": [65.0, 65.0]},
            ],
            "evidence": [{"kind": "file", "ref": "docs/analytics/retention.csv"}],
        },
        {
            "type": "numbered",
            "items": ["Instrument activation.", "Remove credit expiry."],
        },
        {
            "type": "quote",
            "text": "Your credits don't expire.",
            "attribution": "the wedge",
        },
        {"type": "callout", "tone": "warn", "text": "One figure here is unsourced on purpose."},
        {"type": "page_break"},
        {"type": "heading", "level": 1, "text": "Appendix"},
        {"type": "paragraph", "text": "Raw counts, reproducible from the ledger."},
    ],
}


@pytest.fixture()
def spec_dict() -> dict:
    import copy

    return copy.deepcopy(SPEC)


@pytest.fixture()
def spec(spec_dict):  # noqa: ANN001
    from navig_deliverables import ReportSpec

    return ReportSpec.from_dict(spec_dict)


@pytest.fixture()
def tokens():
    from navig_deliverables import load_tokens

    return load_tokens("navig")


@pytest.fixture()
def out_docx(tmp_path):
    return tmp_path / "report.docx"


@pytest.fixture()
def out_pptx(tmp_path):
    return tmp_path / "deck.pptx"


@pytest.fixture()
def out_xlsx(tmp_path):
    return tmp_path / "sheet.xlsx"
