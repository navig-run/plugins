"""The deck renderer: escaping first, honesty badges second, artifacts third."""

from __future__ import annotations

import json
from pathlib import Path

from navig_debrief.present import render_presentation, write_presentation
from navig_debrief.presentation import (
    load_presentation,
    plan_skeleton,
    presentation_from_raw,
    presentation_from_story,
)

from .test_presentation import _facts


def _deck(**over) -> object:
    raw = {
        "mode": "completed",
        "title": "Deck & <title>",
        "subtitle": "s",
        "slides": [
            {
                "id": "hero",
                "kind": "hero",
                "title": "Deck & <title>",
                "eyebrow": "Result",
                "headline": 'Shipped <script>alert(1)</script> "quoted"',
                "points": ["one & two"],
                "pill": "completed",
                "meta": [{"label": "window", "value": "5 min"}],
                "notes": "say this out loud",
            },
            {
                "id": "flow",
                "kind": "diagram",
                "title": "How",
                "engine": "flow",
                "steps": [{"title": "Ingest"}, {"title": "Render"}],
            },
        ],
    }
    raw.update(over)
    return presentation_from_raw(raw)


def test_escapes_everything_and_leaves_no_placeholders() -> None:
    html_text = render_presentation(_deck())
    assert "<script>alert(1)</script>" not in html_text
    assert "&lt;script&gt;" in html_text
    assert "Deck &amp; &lt;title&gt;" in html_text
    assert not html_text.count("{{")


def test_slides_render_with_identity_attributes() -> None:
    html_text = render_presentation(_deck())
    assert html_text.count('class="slide ') == 2
    assert 'data-id="hero"' in html_text
    assert 'data-notes="say this out loud"' in html_text
    assert "1&#8202;/&#8202;2" in html_text  # TOTAL placeholder replaced
    assert 'aria-label="Slide 1 of 2' in html_text


def test_kind_context_classes_reach_the_stylesheet() -> None:
    """Regression: `.hero .x` selectors need a bare `hero` class on the section.

    The first render shipped `slide-hero` only, so every kind-scoped block
    (hero meta, problem statement, diagram frame, evidence frame…) silently
    fell back to unstyled markup — seen in a real screenshot before fixing.
    """
    html_text = render_presentation(_deck())
    assert '<section class="slide slide-hero hero"' in html_text
    assert '<section class="slide slide-diagram diagram"' in html_text
    # Layout kinds style an INNER wrapper; the section must not take the class.
    assert '<section class="slide slide-showcase showcase"' not in html_text
    rich = render_presentation(
        presentation_from_raw(
            {
                "title": "T",
                "slides": [
                    {"id": "hero", "kind": "hero", "title": "T", "headline": "x"},
                    {"id": "s", "kind": "showcase", "title": "s", "points": ["p"]},
                    {"id": "e", "kind": "evidence", "title": "e", "technical": True,
                     "items": [{"label": "k", "value": "v"}]},
                ],
                "technical": True,
            }
        )
    )
    assert '<section class="slide slide-showcase"' in rich
    assert 'class="slide slide-showcase showcase"' not in rich
    assert '<section class="slide slide-evidence evidence"' in rich


def test_hero_never_repeats_itself() -> None:
    deck = presentation_from_raw(
        {
            "title": "Same",
            "slides": [{"id": "hero", "kind": "hero", "title": "Same", "headline": "Same"}],
        }
    )
    html_text = render_presentation(deck)
    # title == headline: rendered once as the <h1>, never repeated below it.
    assert "<h1>Same</h1>" in html_text
    assert '<p class="headline">Same</p>' not in html_text

    # Titleless hero (the LLM often omits it): headline becomes the heading itself.
    bare = presentation_from_raw(
        {
            "title": "Deck",
            "slides": [{"id": "hero", "kind": "hero", "headline": "The full ask"}],
        }
    )
    bare_html = render_presentation(bare)
    assert "<h1>The full ask</h1>" in bare_html
    assert bare_html.count("The full ask") == 1  # only the <h1> — nothing repeats it
    assert '<p class="headline">The full ask</p>' not in bare_html


def test_plan_deck_wears_the_proposed_band() -> None:
    plan_html = render_presentation(plan_skeleton("a new widget"))
    assert 'class="plan-band"' in plan_html
    assert 'data-mode="plan"' in plan_html
    done_html = render_presentation(_deck())
    assert 'class="plan-band"' not in done_html
    assert 'data-mode="completed"' in done_html


def test_cdn_libraries_only_for_real_diagrams() -> None:
    flow_only = render_presentation(_deck())
    assert "cdn.jsdelivr.net" not in flow_only
    mermaid_deck = presentation_from_raw(
        {
            "title": "D",
            "slides": [
                {"id": "hero", "kind": "hero", "headline": "h"},
                {"id": "m", "kind": "diagram", "title": "t", "engine": "mermaid",
                 "diagram": "flowchart LR\n a --> b"},
            ],
        }
    )
    with_mermaid = render_presentation(mermaid_deck)
    assert "mermaid@12" in with_mermaid
    assert "markmap-lib" not in with_mermaid


def test_flow_diagram_renders_steps() -> None:
    html_text = render_presentation(_deck())
    assert 'class="flow"' in html_text
    assert 'class="t">Ingest</div>' in html_text
    assert 'class="mermaid-src" data-mermaid' not in html_text  # the JS selector string still mentions it


def test_missing_capture_becomes_an_honest_schematic(tmp_path: Path) -> None:
    deck = presentation_from_raw(
        {
            "title": "T",
            "slides": [
                {"id": "hero", "kind": "hero", "headline": "h"},
                {
                    "id": "ba",
                    "kind": "before_after",
                    "title": "The change",
                    "before": {"label": "before", "src": "gone.png"},
                    "after": {"label": "after", "schematic": "the new screen"},
                },
            ],
        }
    )
    html_text = render_presentation(deck, base_dir=tmp_path)
    assert "capture not found" in html_text
    assert "no capture available" in html_text
    assert "the new screen" in html_text
    assert 'class="arrow"' in html_text


def test_local_capture_embeds_as_data_uri(tmp_path: Path) -> None:
    png = tmp_path / "shot.png"
    png.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06"
        b"\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    deck = presentation_from_raw(
        {
            "title": "T",
            "slides": [
                {"id": "hero", "kind": "hero", "headline": "h"},
                {"id": "s", "kind": "showcase", "title": "look",
                 "media": {"src": "shot.png", "label": "the app"}},
            ],
        }
    )
    html_text = render_presentation(deck, base_dir=tmp_path)
    assert "data:image/png;base64," in html_text
    assert "capture not found" not in html_text


def test_evidence_and_technical_stay_out_of_default_decks() -> None:
    plain = render_presentation(presentation_from_story(_facts()))
    assert "Evidence appendix" not in plain
    assert "Developer detail" not in plain
    tech = render_presentation(presentation_from_story(_facts(), technical=True))
    assert "Evidence appendix" in tech
    # The evidence lives in the embedded data either way, never rendered by default.
    assert '"digest"' in plain


def test_write_presentation_round_trips(tmp_path: Path) -> None:
    deck = presentation_from_story(_facts())
    target = write_presentation(deck, tmp_path)
    assert target.name == "presentation.html"
    spec_path = tmp_path / "presentation.json"
    assert spec_path.is_file()
    again = load_presentation(spec_path)
    assert again.title == deck.title
    assert len(again.slides) == len(deck.slides)
    html_text = target.read_text(encoding="utf-8")
    assert json.dumps  # imported for spec sanity
    assert 'id="deck"' in html_text


def test_markmap_slides_draw_into_an_svg_from_the_transform_root() -> None:
    """Markmap.create needs an <svg> and the transform's `.root` — a div stays blank."""
    script = (Path(__file__).resolve().parents[1] / "assets" / "presentation.js").read_text(
        encoding="utf-8")
    assert "Markmap.create(node," not in script
    assert ".transform(md).root" in script
    assert 'node.innerHTML = "<svg></svg>"' in script
    assert 'Markmap.create(node.querySelector("svg")' in script
    styles = (Path(__file__).resolve().parents[1] / "assets" / "presentation.css").read_text(
        encoding="utf-8")
    assert ".markmap-host svg { width: 100%; height: 100%; }" in styles


def test_print_styles_and_reduced_motion_present() -> None:
    html_text = render_presentation(_deck())
    assert "@media print" in html_text
    assert "prefers-reduced-motion" in html_text
    assert "page-break-after: always" in html_text
    # The live-session pill needs its own styling, not the completed cyan.
    assert ".pill.in-progress" in html_text
