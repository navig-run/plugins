"""The DOM contract — the anchors the whole feature rests on.

These are not "tests of a string": each one names an anchor that was read off the live app
and that the driver's logic depends on. If a redesign changes one, this file fails *before*
anyone discovers it as a mysterious timeout, and `dom.py` is the single place to fix it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile

import pytest

from navig_perplexity import dom

JS_PROGRAMS = {
    "SNAPSHOT": dom.SNAPSHOT,
    "EXTRACT_ANSWER": dom.EXTRACT_ANSWER,
    "LAST_QUESTION": dom.LAST_QUESTION,
    "OPEN_MODEL_MENU": dom.OPEN_MODEL_MENU,
    "LIST_MODELS": dom.LIST_MODELS,
    "MARK_MODEL": dom.MARK_MODEL,
    "MARK_NEW_CHAT": dom.MARK_NEW_CHAT,
    "THREADS": dom.THREADS,
    "MARK_THREAD": dom.MARK_THREAD,
    "READ_MODE": dom.READ_MODE,
    "MARK_MODE_BUTTON": dom.MARK_MODE_BUTTON,
    "MARK_MODE_CHEVRON": dom.MARK_MODE_CHEVRON,
    "MARK_MODE_ITEM": dom.MARK_MODE_ITEM,
    "REASONING_CONTROLS": dom.REASONING_CONTROLS,
    "SIDEBAR_ROWS": dom.SIDEBAR_ROWS,
    "MARK_SESSION_OPTIONS": dom.MARK_SESSION_OPTIONS,
    "MARK_ACTIVE_SESSION_OPTIONS": dom.MARK_ACTIVE_SESSION_OPTIONS,
    "MARK_ROW_TITLE": dom.MARK_ROW_TITLE,
    "MARK_SESSION_ITEM": dom.MARK_SESSION_ITEM,
    "DELETE_DIALOG": dom.DELETE_DIALOG,
    "MARK_DIALOG_ACTION": dom.MARK_DIALOG_ACTION,
    "FIRST_QUESTION": dom.FIRST_QUESTION,
    "MARK_TOOLS_MENU": dom.MARK_TOOLS_MENU,
    "TOOLS_ITEMS": dom.TOOLS_ITEMS,
    "MARK_TOOLS_ITEM": dom.MARK_TOOLS_ITEM,
    "FILE_INPUT": dom.FILE_INPUT,
    "ATTACHMENTS": dom.ATTACHMENTS,
    "CLEAR_ATTACHMENTS": dom.CLEAR_ATTACHMENTS,
}


def test_the_composer_is_the_contenteditable_by_id():
    assert dom.ASK_INPUT == "#ask-input"


def test_submit_is_found_by_its_aria_label():
    assert dom.SUBMIT == 'button[aria-label="Submit"]'


def test_messages_are_found_by_their_renderer_attribute():
    assert dom.MESSAGE == '[data-renderer="lm"]'


def test_an_answer_is_the_prose_classed_renderer():
    assert dom.ANSWER_CLASS == "prose"


def test_the_only_busy_signal_is_the_stop_button():
    """On an empty composer Submit is ABSENT, so "no Submit" cannot mean "streaming"."""
    assert "Stop response" in dom.SNAPSHOT or "^stop" in dom.SNAPSHOT
    assert "streaming" in dom.SNAPSHOT
    assert "idle: !!composer && !streaming" in dom.SNAPSHOT


def test_the_model_picker_is_the_rightmost_menu_trigger_in_the_composer():
    for program in (dom.SNAPSHOT, dom.OPEN_MODEL_MENU):
        assert 'button[aria-haspopup="menu"][aria-label]' in program
        assert "triggers.sort" in program
        assert "triggers[triggers.length - 1]" in program


def test_the_model_menu_reads_radios_and_treats_menuitems_as_gated():
    assert '[role="menuitemradio"],[role="menuitem"]' in dom.LIST_MODELS
    assert "aria-checked" in dom.LIST_MODELS


def test_citations_are_stripped_from_the_answer_text_but_kept_as_sources():
    assert "data-pplx-citation-url" in dom.EXTRACT_ANSWER
    assert "[data-pplx-citation]" in dom.EXTRACT_ANSWER
    assert "sources" in dom.EXTRACT_ANSWER


def test_the_answer_walker_writes_list_markers_itself():
    """A detached clone's innerText has no block breaks — the walker must supply them."""
    assert "nodeType === 3" in dom.EXTRACT_ANSWER
    assert "tag === 'LI'" in dom.EXTRACT_ANSWER
    assert "parent.tagName === 'OL'" in dom.EXTRACT_ANSWER
    assert "cloneNode" not in dom.EXTRACT_ANSWER


def test_the_sidebar_row_is_found_by_text_not_by_child_count():
    """The options button sits inside a 27px icon wrapper; counting children found nothing."""
    assert "row.innerText" in dom._ROWS_JS
    assert "Session options" in dom._ROWS_JS


@pytest.mark.parametrize("name", sorted(JS_PROGRAMS))
def test_every_program_is_valid_javascript(name):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed — can only check the programs on a machine with it")
    source = JS_PROGRAMS[name]
    handle = tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8")
    try:
        handle.write(f"const program = {source};\n")
        handle.close()
        out = subprocess.run(  # noqa: S603 - node, resolved path, no shell
            [node, "--check", handle.name],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        try:
            os.unlink(handle.name)
        except OSError:  # pragma: no cover - the temp file is already gone
            pass
    assert out.returncode == 0, f"{name} is not valid JavaScript: {out.stderr.strip()[:400]}"

# ── modes and reasoning ──────────────────────────────────────────────────


def test_the_mode_toggle_is_read_from_its_pressed_button():
    """Search ⇄ Computer is a two-button toggle; the pressed one names the mode."""
    assert "aria-pressed" in dom.READ_MODE
    assert "'computer'" in dom.READ_MODE and "'search'" in dom.READ_MODE


def test_deep_research_is_detected_as_a_control_not_a_url():
    assert "deep\\s*research" in dom.READ_MODE
    assert "aria-haspopup" in dom.READ_MODE  # a menu trigger is not the active mode


def test_the_mode_chevron_is_the_documented_testid():
    assert "ask-input-mode-toggle-chevron-slot" in dom.MARK_MODE_CHEVRON


def test_a_mode_menu_entry_is_matched_by_its_label_prefix():
    assert '[role="menuitem"]' in dom.MARK_MODE_ITEM
    assert "startsWith" in dom.MARK_MODE_ITEM
    assert "aria-disabled" in dom.MARK_MODE_ITEM  # a disabled entry is reported, never clicked


def test_the_mode_button_is_matched_exactly_not_fuzzily():
    """A composer has "Search", "Computer", "Dictation", "Submit" — a substring match would
    also hit "Search sessions" in the sidebar, so the match is on the exact text or aria-label."""
    assert "text === want || aria === want" in dom.MARK_MODE_BUTTON


def test_a_reasoning_toggle_is_searched_for_even_though_this_build_has_none():
    """The account's reasoning is encoded in model names today. If a build ships a switch,
    the probe finds it — the routing policy then has something real to drive."""
    assert 'role="switch"' in dom.REASONING_CONTROLS
    assert "reasoning|thinking|think|effort" in dom.REASONING_CONTROLS


# ── cleaning up after a session ──────────────────────────────────────────


def test_a_session_row_is_found_by_its_options_trigger():
    """The app exposes no ids in the DOM: a conversation is its row text (the first prompt)."""
    assert 'button[aria-label="Session options"]' in dom.SIDEBAR_ROWS
    assert 'aria-current' in dom.SIDEBAR_ROWS


def test_a_row_is_matched_on_a_normalised_prefix_never_by_position():
    assert "replace(/\\s+/g, ' ')" in dom.MARK_SESSION_OPTIONS
    assert "startsWith" in dom.MARK_SESSION_OPTIONS
    assert "candidates" in dom.MARK_SESSION_OPTIONS  # ambiguity is reported, not resolved


def test_the_delete_confirmation_is_recognised_by_its_own_text():
    assert "delete\\s*session" in dom.DELETE_DIALOG
    assert "buttons" in dom.DELETE_DIALOG
    assert 'role="alertdialog"' in dom.MARK_DIALOG_ACTION or 'role="dialog"' in dom.MARK_DIALOG_ACTION


def test_the_confirmation_button_is_marked_inside_the_dialog_only():
    assert "data-navig-dialog-action" in dom.MARK_DIALOG_ACTION
    assert "dialog.querySelectorAll('button')" in dom.MARK_DIALOG_ACTION



# ── capabilities: the one menu that exposes modes, connectors and uploads ──


def test_the_tools_menu_is_reached_by_its_aria_label():
    assert "Add files or tools" in dom.MARK_TOOLS_MENU


def test_the_tools_menu_reports_role_and_checked_state():
    """A radio can be selected, a checkbox toggled, a plain menuitem cannot — the caller
    decides what it may click from exactly these attributes."""
    for key in ("menuitem", "menuitemradio", "menuitemcheckbox"):
        assert key in dom.TOOLS_ITEMS
    assert "aria-checked" in dom.TOOLS_ITEMS


def test_a_tools_entry_is_matched_by_its_label_prefix():
    assert "startsWith(want)" in dom.MARK_TOOLS_ITEM
    assert "data-navig-tools-item" in dom.MARK_TOOLS_ITEM


def test_the_file_input_is_discovered_rather_than_assumed():
    assert 'input[type="file"]' in dom.FILE_INPUT
    assert "multiple" in dom.FILE_INPUT


def test_attachments_are_read_from_the_chip_aria_labels():
    """The app gives each chip a remove/preview button naming the file — that is the handle."""
    assert "remove-uploaded-file" in dom.ATTACHMENTS
    assert "Preview" in dom.ATTACHMENTS
    assert "remove-uploaded-file" in dom.CLEAR_ATTACHMENTS
