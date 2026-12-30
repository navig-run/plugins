"""UI writes: confirmation gates, navigation-wedge honesty and verified state flips."""

from __future__ import annotations

import pytest

from navig_youtube_music import writes
from navig_youtube_music.errors import MusicError


class FakeSession:
    """A scripted CDP session: enough surface for the UI writer, no app involved."""

    def __init__(
        self,
        *,
        url="https://music.youtube.com/library/playlists",
        rows=None,
        buttons=None,
        menu_items=None,
        dialog_buttons=None,
        dialog_text="",
        on_release=None,
        nav_url=None,
    ) -> None:
        self.url = url
        self.rows = list(rows or [])
        self.buttons = buttons
        self.menu_items = list(menu_items or [])
        self.dialog_buttons = list(dialog_buttons or [])
        self.dialog_text = dialog_text
        self.on_release = on_release
        self.nav_url = nav_url
        self.calls: list[tuple[str, dict]] = []
        self.dialogs_open = bool(dialog_buttons)
        self.releases = 0

    # CDP ------------------------------------------------------------------
    def evaluate(self, expression, *, await_promise=True):
        if "el.click(); return true;" in expression:
            self.releases += 1
            if self.on_release:
                self.on_release(self, self.releases)
            return True
        if expression.strip() == "location.href":
            return self.nav_url or self.url
        if "ytmusic-menu-popup-renderer" in expression:
            if "getBoundingClientRect" in expression:
                return {"x": 10.0, "y": 10.0} if self.menu_items else None
            return self.menu_items if self.menu_items else None
        if "ytmusic-two-row-item-renderer, ytmusic-responsive-list-item-renderer" in expression:
            if ".map(" in expression:
                return self.rows
            return {"x": 10.0, "y": 10.0}
        if "ytmusic-dialog" in expression and "innerText" in expression:
            if not self.dialogs_open:
                return None
            return {"text": self.dialog_text, "buttons": self.dialog_buttons}
        if "save to library|remove from library" in expression:
            return self.buttons
        if "tp-yt-paper-input" in expression:
            return True
        if "New playlist" in expression:
            return {"x": 10.0, "y": 10.0}
        if "scrollIntoView" in expression or "return !!row" in expression:
            return True
        if "getBoundingClientRect" in expression or "getClientRects" in expression:
            return {"x": 10.0, "y": 10.0}
        if "document.querySelector('button')" in expression:
            return True
        return None

    def dispatch_navigation(self, endpoint):
        self.calls.append(("navigate", endpoint))
        return {"ok": True}

    def call(self, method, params=None):
        self.calls.append((method, params or {}))
        if method == "Page.navigate":
            if self.nav_url is None:
                raise MusicError("CDP_PROTOCOL_ERROR", "navigation aborted")
            self.url = self.nav_url
        if method == "Input.dispatchMouseEvent" and (params or {}).get("type") == "mouseReleased":
            self.releases += 1
            if self.on_release:
                self.on_release(self, self.releases)
        return {}

    def wait_for_js(self, expression, *, timeout=12.0, interval=0.35):
        return True

    def verify_page(self):
        return {"ready": True}


def test_delete_playlist_requires_yes():
    with pytest.raises(MusicError) as caught:
        writes.delete_playlist(FakeSession(), "NAVIG Test", confirm=False)
    assert caught.value.code == "DESTRUCTIVE_CONFIRMATION_REQUIRED"


def test_delete_upload_requires_yes():
    with pytest.raises(MusicError) as caught:
        writes.delete_upload(FakeSession(), "NAVIG Music", confirm=False)
    assert caught.value.code == "DESTRUCTIVE_CONFIRMATION_REQUIRED"


def test_wedged_renderer_raises_app_unresponsive_with_restart_hint():
    session = FakeSession(url="https://music.youtube.com/watch?v=x")
    with pytest.raises(MusicError) as caught:
        writes.UI(session, timeout=0.05).go(
            "https://music.youtube.com/library/playlists", expect="/library/playlists"
        )
    assert caught.value.code == "APP_UNRESPONSIVE"
    assert "reopen" in caught.value.hint.lower()


def test_missing_menu_item_states_the_actual_items():
    ui = writes.UI(FakeSession(menu_items=["Play next", "Add to queue"]))
    with pytest.raises(MusicError) as caught:
        ui.click_menu_item("Delete playlist")
    assert caught.value.code == "UI_CONTROL_NOT_FOUND"
    assert caught.value.details["menu_items"] == ["Play next", "Add to queue"]


def test_set_library_saved_reports_no_change_when_already_saved():
    session = FakeSession(
        url="https://music.youtube.com/playlist?list=OLAK5uy_x",
        buttons={"aria": "Remove from library", "pressed": "true"},
    )
    result = writes.set_library_saved(
        session,
        page_url="https://music.youtube.com/playlist?list=OLAK5uy_x",
        expect="list=",
        saved=True,
    )
    assert result["changed"] is False


def test_set_library_saved_verifies_the_aria_flip():
    def flip(session, _release):
        session.buttons = {"aria": "Remove from library", "pressed": "true"}

    session = FakeSession(
        url="https://music.youtube.com/playlist?list=OLAK5uy_x",
        buttons={"aria": "Save to library", "pressed": "false"},
        on_release=flip,
    )
    result = writes.set_library_saved(
        session,
        page_url="https://music.youtube.com/playlist?list=OLAK5uy_x",
        expect="list=",
        saved=True,
    )
    assert result["changed"] is True
    assert result["after"]["aria"] == "Remove from library"
    assert result["verification"]["aria_pressed"] == "true"


def test_create_playlist_waits_for_the_new_row():
    def add_row(session, release):
        if release >= 2:  # New playlist click, then the dialog's Create click
            session.rows.append("NAVIG Test Playlist • 0 tracks")
            session.dialogs_open = False

    session = FakeSession(
        rows=["Liked Music Auto playlist"],
        dialog_buttons=["Cancel", "Create", "Done"],
        dialog_text="New playlist Title",
        on_release=add_row,
    )
    result = writes.create_playlist(session, "NAVIG Test Playlist")
    assert result["changed"] is True
    assert any("NAVIG Test Playlist" in row for row in result["rows"])


def test_delete_playlist_verifies_row_removal():
    def remove_row(session, release):
        if release >= 2:  # row-menu click, then the confirmation Delete
            session.rows = [row for row in session.rows if "NAVIG Test" not in row]
            session.dialogs_open = False

    session = FakeSession(
        rows=["NAVIG Test Playlist • 1 track", "Ambience • 14 tracks"],
        menu_items=["Edit playlist", "Delete playlist"],
        dialog_buttons=["Cancel", "Delete"],
        dialog_text="Delete playlist Are you sure?",
        on_release=remove_row,
    )
    result = writes.delete_playlist(session, "NAVIG Test Playlist", confirm=True)
    assert result["deleted"] == "NAVIG Test Playlist"
    assert not any("NAVIG Test" in row for row in result["rows"])


def test_row_matching_is_case_insensitive():
    session = FakeSession(rows=["NAVIG Test Playlist • 1 track"])
    ui = writes.UI(session)
    assert ui.row_matching("navig test") == "NAVIG Test Playlist • 1 track"
    assert ui.row_matching("absent") is None
