"""The mail notification card: readable columns, a code you can copy, an honest cap."""

from __future__ import annotations

import pytest

from navig_email import tg_cards


def _entry(tag="Account recovery", who="GitHub", subject="Your code", snippet="Your verification code is 731904"):
    return {"tag": tag, "who": who, "subject": subject, "snippet": snippet}


def test_the_card_puts_the_signals_in_columns() -> None:
    card = tg_cards.notification_card([_entry()], title="One-time code", account="inbox@example.com")
    html = card.rich_html()
    assert "<h2>📧 One-time code</h2>" in html
    assert "inbox@example.com" in html
    assert "<th>Rule</th><th>From</th><th>Subject</th>" in html
    assert "<b>Account recovery</b>" in html
    assert "Your code" in html


def test_the_first_snippet_is_a_quote_not_a_wall_of_text() -> None:
    html = tg_cards.notification_card([_entry()]).rich_html()
    assert "<blockquote>" in html
    assert "731904" in html


def test_a_verification_code_gets_its_own_copy_button() -> None:
    card = tg_cards.notification_card([_entry()])
    rows = card.keyboard() or []
    assert rows, "a code must be copyable"
    button = rows[0][0]
    assert button["copy_text"]["text"] == "731904"
    assert button.get("style") == "primary"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Your verification code is 731904", "731904"),
        ("code: 4821 — expires in 10 minutes", "4821"),
        ("Invoice 2026-10-27 for 19.99", ""),  # dates and amounts are not codes
        ("order 12345678 (8 digits)", "12345678"),
        ("nothing here", ""),
    ],
)
def test_code_detection_is_deliberately_narrow(text: str, expected: str) -> None:
    assert tg_cards.code_in(text) == expected


def test_the_table_is_capped_and_says_how_many_were_left_out() -> None:
    entries = [_entry(subject=f"m{i}") for i in range(tg_cards.MAX_ROWS + 3)]
    card = tg_cards.notification_card(entries)
    html = card.rich_html()
    assert "… and 3 more" in html
    assert f"m{tg_cards.MAX_ROWS}" not in html  # the ninth row is the first omitted


def test_the_old_text_lines_still_render_as_a_card() -> None:
    line = "• <b>Computers</b> — GitHub · PR review\n  <i>Codex left a comment</i>"
    card = tg_cards.notification_card([line], title="Account recovery")
    html = card.rich_html()
    assert "<b>Computers</b>" in html
    assert "GitHub" in html and "PR review" in html
    assert "Codex left a comment" in html


def test_an_empty_notification_says_so() -> None:
    html = tg_cards.notification_card([]).rich_html()
    assert "No message matched a rule" in html


def test_the_footer_promises_only_what_the_buttons_do() -> None:
    card = tg_cards.notification_card([_entry()])
    assert "nothing is opened or replied to for you" in card.footer


def test_no_callback_buttons_so_it_works_in_a_business_chat() -> None:
    card = tg_cards.notification_card([_entry()])
    rows = card.keyboard() or []
    assert all("callback_data" not in b for row in rows for b in row)
