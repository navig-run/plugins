"""Which window of the app to drive — the ranking that keeps a wedged route from winning.

Read off the live app on 2026-10-19: after a conversation was deleted the app left
``http://perplexity.localhost/search/`` showing "Internal Error", while the main window
(``/?error=invalidThread&id=…``) still had a working composer and ``taskbar.html`` carried a
decorative one. The old picker chose by URL shape, picked the broken route, and reported
"the app's composer never appeared" for an app that was fine.
"""

from __future__ import annotations

from navig_perplexity import dom
from navig_perplexity.driver import _is_aux, page_rank


def test_a_working_composer_always_beats_a_pretty_url():
    broken_conversation = "http://perplexity.localhost/search/9fc99ac9-4a41-4684-8e14-64e82542bcc3"
    usable_main_window = "http://perplexity.localhost/?error=invalidThread&id=9fc99ac9"
    assert page_rank(usable_main_window, True) < page_rank(broken_conversation, False)


def test_a_real_conversation_beats_the_bare_composer_route():
    conversation = "http://perplexity.localhost/search/9fc99ac9-4a41-4684-8e14-64e82542bcc3"
    bare = "http://perplexity.localhost/search/"
    root = "http://perplexity.localhost/"
    assert page_rank(conversation, True) < page_rank(bare, True) < page_rank(root, True)


def test_no_window_can_be_mistaken_for_a_usable_one():
    assert page_rank("http://perplexity.localhost/", False) == (1, 3)
    assert page_rank("http://perplexity.localhost/", True) == (0, 2)


def test_the_auxiliary_windows_are_never_candidates():
    for url in (
        "http://perplexity.localhost/taskbar.html",
        "http://perplexity.localhost/appbar.html",
        "http://perplexity.localhost/voice.html",
        "http://perplexity.localhost/fullscreen-notice.html",
    ):
        assert _is_aux(url), url


def test_the_chat_marker_is_what_makes_a_conversation():
    assert dom.CHAT_URL_MARKER in "http://perplexity.localhost/search/abc-123"
    assert dom.CHAT_URL_MARKER not in "http://perplexity.localhost/"
