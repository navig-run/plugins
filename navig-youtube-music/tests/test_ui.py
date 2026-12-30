"""DOM parsing and resolution policy — the pure half of the CDP transport."""

from __future__ import annotations

from navig_youtube_music import ui
from navig_youtube_music.models import SearchCandidate, normalize_text


def test_rows_are_typed_from_ids_not_display_text(fixture):
    rows = fixture("search_rows.json")
    candidates = ui.parse_rows(rows)
    kinds = {candidate.title: candidate.kind for candidate in candidates}
    assert kinds["Daft Punk"] == "artist"
    assert kinds["Random Access Memories"] == "album"
    assert kinds["One More Time"] == "song"
    assert kinds["Ambience"] == "playlist"


def test_zero_width_only_rows_are_dropped(fixture):
    candidates = ui.parse_rows(fixture("search_rows.json"))
    assert all(candidate.title.strip() for candidate in candidates)
    assert "\u200e" not in [candidate.title for candidate in candidates]


def test_watch_playlist_shortcut_is_not_a_song(fixture):
    candidates = ui.parse_rows(fixture("search_rows.json"))
    shuffle_all = [candidate for candidate in candidates if candidate.title == "Shuffle all"]
    assert shuffle_all == [], "a watch?playlist= shortcut has no video id and is not a song"


def test_playlist_id_is_normalized_from_browse_id_href_or_liked_music(fixture):
    candidates = ui.parse_rows(fixture("library_rows.json"), provenance="cdp:library")
    by_title = {candidate.title: candidate for candidate in candidates}
    assert by_title["Liked Music"].playlist_id == "LM"
    assert by_title["Ambience"].playlist_id == "PLa4PpHGkgaKHB_BM3y5f1EVbDM4l7KhIv"
    assert by_title["Beats"].playlist_id == "PLa4PpHGkgaKEK9mT568QuzehoTmv3NQVd"


def test_library_rows_without_a_playlist_id_are_filterable(fixture):
    candidates = ui.parse_rows(fixture("library_rows.json"), provenance="cdp:library")
    with_ids = [candidate for candidate in candidates if candidate.playlist_id]
    assert [candidate.title for candidate in with_ids] == ["Liked Music", "Ambience", "Beats"]


def test_history_groups_and_ids(fixture):
    entries = ui.parse_history(fixture("history_rows.json"))
    assert [entry.time_group for entry in entries] == ["Today", "Today", "This week"]
    assert entries[0].video_id == "mk6uD-Kiy3Q"
    assert entries[1].video_id == "qe8Q7mjxjig", "video id may come from the data or the href"


def test_exact_title_wins_over_fuzzy_results():
    rows = [
        SearchCandidate(title="One More Time (Radio Edit)", kind="song", video_id="A" * 11),
        SearchCandidate(title="ONE MORE TIME", kind="song", video_id="B" * 11),
        SearchCandidate(title="One More Time Karaoke", kind="song", video_id="C" * 11),
    ]
    ordered = ui.parse_candidates(rows, "one more time")
    assert ordered[0].video_id == "B" * 11


def test_artist_and_title_tokens_raise_the_right_candidate():
    rows = [
        SearchCandidate(title="Around the World", kind="song", video_id="A" * 11,
                        subtitle="Daft Punk"),
        SearchCandidate(title="One More Time", kind="song", video_id="B" * 11,
                        subtitle="Daft Punk"),
    ]
    ordered = ui.parse_candidates(rows, "daft punk one more time")
    assert ordered[0].video_id == "B" * 11


def test_normalize_text_is_case_and_punctuation_insensitive():
    assert normalize_text("DJ PoolBoi - I Know You Tried!") == normalize_text(
        "dj poolboi i know you tried"
    )
    assert normalize_text("Two  spaces") == "two spaces"


def test_active_route_scope_is_in_every_reader():
    """A document-wide query read 241 rows (a hidden previous page) for 14 visible tracks."""
    for scaffold in (ui.READ_ROWS_JS, ui.READ_HISTORY_JS, ui._ROWS_SIGNATURE_JS):
        assert "ytmusic-app-layout #content" in scaffold
        assert "YTMUSIC-BROWSE-RESPONSE" in scaffold
        assert "YTMUSIC-SEARCH-PAGE" in scaffold


def test_search_readiness_requires_the_matching_query():
    assert "/search" in ui._SEARCH_READY_JS
    assert "searchParams.get('q')" in ui._SEARCH_READY_JS
    assert "ytmusic-search-page" in ui._SEARCH_READY_JS
