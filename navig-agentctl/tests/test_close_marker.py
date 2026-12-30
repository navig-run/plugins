"""The strict close-out marker parser — the one completion signal."""

from __future__ import annotations

from navig_agentctl.close_marker import CLOSE_MARKER, final_nonblank_line, is_close_marker


def test_exact_final_line_is_the_marker():
    assert is_close_marker("Done.\nSESSION CLOSED") is True
    assert is_close_marker("Done.\nSESSION CLOSED   ") is True  # trailing whitespace
    assert is_close_marker("Done.\n**SESSION CLOSED**") is True  # thin markdown wrapper
    assert is_close_marker(CLOSE_MARKER) is True
    assert final_nonblank_line("a\n\n b \n\n") == "b"


def test_lowercase_is_not_the_marker():
    assert is_close_marker("session closed") is False


def test_embedded_or_negated_marker_is_rejected():
    assert is_close_marker("The instruction says SESSION CLOSED but I am not done.") is False
    assert is_close_marker("Do NOT write SESSION CLOSED until finished.") is False
    assert is_close_marker("SESSION CLOSED\nbut I still have one item left") is False


def test_marker_must_be_the_last_line():
    assert final_nonblank_line("SESSION CLOSED\n- one leftover") == "- one leftover"
    assert is_close_marker("SESSION CLOSED\n- one leftover") is False
