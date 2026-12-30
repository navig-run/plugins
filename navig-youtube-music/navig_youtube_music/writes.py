"""Writes through the app's own UI — library saves, playlists, queue edits, upload deletion.

The app's local API can play, queue and like; it cannot save an album to the library, create
or delete a playlist, remove a queue item or delete an upload. Those exist only as rendered
UI. This module drives them with real browser input and then **reads the app's state back**:

* a click is only a request — every write is verified against a changed DOM/API fact
  (``aria-pressed`` flipped, the row appeared/disappeared, the queue/now-playing changed);
* dialogs and menus are located by their visible text, not by brittle CSS chains, and a
  missing control raises ``UI_CONTROL_NOT_FOUND`` with the menu's actual items as evidence;
* **the app can wedge after UI writes** (measured 2026-10-21: the in-page router stops
  navigating, ``Page.navigate`` returns ``net::ERR_ABORTED`` and the API's ``/nav/watch``
  times out). :meth:`UI.go` detects that and raises ``APP_UNRESPONSIVE`` with the one honest
  remedy — the operator restarts the app; NAVIG never does.
"""

from __future__ import annotations

import json
import time
from typing import Any, Iterable

from . import cdp as cdpmod
from .errors import (
    APP_UNRESPONSIVE,
    DESTRUCTIVE_CONFIRMATION_REQUIRED,
    UI_CONTROL_NOT_FOUND,
    VERIFICATION_FAILED,
    MusicError,
)

LIBRARY_PLAYLISTS = "https://music.youtube.com/library/playlists"
UPLOADS = "https://music.youtube.com/library/uploads"

#: Both renderers appear across the app's list pages.
ROW_SELECTOR = "ytmusic-two-row-item-renderer, ytmusic-responsive-list-item-renderer"

#: The real track list on a playlist page; recommendation shelves use the same row
#: renderer and would otherwise be read as tracks (measured: 36 rows vs 2 real).
PLAYLIST_ROW_SCOPE = "ytmusic-playlist-shelf-renderer"


def _row_selector(*, scope: str = "") -> str:
    """Scope every part of the comma-separated row selector (not just the first)."""
    parts = [part.strip() for part in ROW_SELECTOR.split(",")]
    if not scope:
        return ", ".join(parts)
    return ", ".join(f"{scope} {part}" for part in parts)

_MENU_ITEM_SELECTOR = (
    "tp-yt-paper-item, ytmusic-menu-service-item-renderer, ytmusic-menu-navigation-item-renderer"
)
_POPUP_SELECTOR = "ytmusic-menu-popup-renderer, tp-yt-iron-dropdown"
_DIALOG_SELECTOR = "ytmusic-dialog, tp-yt-paper-dialog, [role=\"dialog\"]"

_ROWS_JS = f"""(() => Array.from(document.querySelectorAll('{ROW_SELECTOR}'))
  .map((row) => (row.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean))()"""

_VISIBLE_DIALOG_JS = f"""(() => {{
  const dialogs = Array.from(document.querySelectorAll('{_DIALOG_SELECTOR}'))
    .filter((el) => el.getClientRects().length > 0);
  return dialogs.length ? dialogs[dialogs.length - 1] : null;
}})()"""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


class UI:
    """Small, honest driver for the app's rendered pages."""

    def __init__(self, session: cdpmod.CDPSession, *, timeout: float = 15.0) -> None:
        self.session = session
        self.timeout = float(timeout)

    # navigation ---------------------------------------------------------------

    def go(self, url: str, *, expect: str, timeout: float | None = None) -> None:
        """Navigate inside the app's SPA, then verify the expected URL fragment.

        A wedged renderer accepts the event but never navigates (and hard navigation is
        aborted by the app), so the failure is surfaced as ``APP_UNRESPONSIVE`` with the
        only real remedy instead of a generic timeout.
        """
        limit = float(timeout if timeout is not None else self.timeout)
        self.session.dispatch_navigation({"urlEndpoint": {"url": url}})
        if self._wait_url(expect, limit=min(limit, 10.0)):
            return
        # One bounded fallback: a full page navigation can succeed where the SPA router is
        # merely stale (it did not when truly wedged; then we report the wedge).
        try:
            self.session.call("Page.enable")
            self.session.call("Page.navigate", {"url": url})
        except MusicError:
            pass
        if self._wait_url(expect, limit=limit):
            return
        raise MusicError(
            APP_UNRESPONSIVE,
            "the app's page stopped navigating — YouTube Music's renderer is wedged",
            "Quit and reopen YouTube Music for Desktop, then retry. NAVIG never restarts the "
            "operator's app. `navig music screenshot` shows the current page.",
            {"expected_url": url, "expected_fragment": expect, "current_url": self.url()},
        )

    def go_endpoint(self, endpoint: dict[str, Any], *, expect: str,
                    expect_path: str = "", timeout: float | None = None) -> None:
        """Navigate via the app's own router with a structured endpoint (album/playlist).

        A playlist URL navigated from some pages (e.g. search) is ignored by the SPA while
        ``browseEndpoint {browseId: "VL<id>"}`` navigates reliably (measured 2026-10-21).
        """
        limit = float(timeout if timeout is not None else self.timeout)
        self.session.dispatch_navigation(dict(endpoint))
        if self._wait_url(expect, limit=min(limit, 10.0), expect_path=expect_path):
            return
        raise MusicError(
            APP_UNRESPONSIVE,
            "the app's page stopped navigating — YouTube Music's renderer is wedged",
            "Quit and reopen YouTube Music for Desktop, then retry. NAVIG never restarts the "
            "operator's app.",
            {"endpoint": endpoint, "expected_fragment": expect, "current_url": self.url()},
        )

    def _wait_url(self, expect: str, *, limit: float, expect_path: str = "") -> bool:
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            current = self.url()
            if expect in current and (not expect_path or expect_path in current):
                return True
            time.sleep(0.25)
        return False

    def url(self) -> str:
        return str(self.session.evaluate("location.href") or "")

    def reload(self) -> None:
        """Full page reload — needed when the SPA re-renders a row from a stale model
        (measured: a playlist rename applies server-side but the row list keeps the old
        title until the page is reloaded)."""
        self.session.call("Page.enable")
        self.session.call("Page.reload", {"ignoreCache": True})
        time.sleep(2.5)
        self.wait_js(
            f"document.querySelectorAll('{ROW_SELECTOR}').length > 0", timeout=20
        )

    # primitives ---------------------------------------------------------------

    def js(self, expression: str) -> Any:
        return self.session.evaluate(expression)

    def wait_js(self, expression: str, *, timeout: float | None = None) -> Any:
        return self.session.wait_for_js(
            expression, timeout=float(timeout if timeout is not None else self.timeout)
        )

    def center(self, expression: str) -> dict[str, float] | None:
        """Evaluate a JS expression returning a visible element's centre, or None."""
        value = self.session.evaluate(expression)
        if not isinstance(value, dict) or "x" not in value or "y" not in value:
            return None
        return {"x": float(value["x"]), "y": float(value["y"])}

    def click(self, rect: dict[str, float] | None) -> bool:
        if not rect:
            return False
        for phase in ("mousePressed", "mouseReleased"):
            self.session.call(
                "Input.dispatchMouseEvent",
                {"type": phase, "x": rect["x"], "y": rect["y"], "button": "left", "clickCount": 1},
            )
            time.sleep(0.05)
        return True

    def js_click(self, expression: str) -> bool:
        """Synthetic click on a rendered element. Needed for menu navigation items: their
        anchor is aria-hidden, so a coordinate click lands on the padding and does nothing
        (measured on Delete playlist, 2026-10-21)."""
        return bool(self.session.evaluate(expression))

    def rows(self, *, scope: str = "") -> list[str]:
        selector = _row_selector(scope=scope)
        expression = (
            f"(() => Array.from(document.querySelectorAll('{selector}'))"
            ".map((row) => (row.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean))()"
        )
        value = self.session.evaluate(expression)
        return list(value or [])

    def row_matching(self, needle: str) -> str | None:
        lowered = needle.strip().lower()
        for text in self.rows():
            if lowered in text.lower():
                return text
        return None

    def wait_rows(self, predicate, *, timeout: float | None = None,
                  scope: str = "") -> list[str]:
        """Poll the rendered rows until *predicate(rows)* is true; returns the last read."""
        deadline = time.monotonic() + float(timeout if timeout is not None else self.timeout)
        rows: list[str] = []
        while time.monotonic() < deadline:
            rows = self.rows(scope=scope)
            if predicate(rows):
                return rows
            time.sleep(0.4)
        raise MusicError(
            VERIFICATION_FAILED,
            "the app's page never reached the expected row state",
            "Re-run `navig music doctor`; if the page is stale, restart the app.",
            {"rows": rows[:20]},
        )

    # menus --------------------------------------------------------------------

    def open_row_menu(self, needle: str, *, scope: str = "") -> bool:
        """Scroll a row into view and open its ⋮ action menu."""
        selector = _row_selector(scope=scope)
        self.session.evaluate(
            "((needle) => {"
            f"const row = Array.from(document.querySelectorAll('{selector}'))"
            ".find((r) => (r.innerText || '').includes(needle));"
            "if (row) row.scrollIntoView({block: 'center'});"
            "return !!row;"
            f"}})({_json(needle)})"
        )
        time.sleep(0.6)
        rect = self.center(
            "(() => {"
            f"const row = Array.from(document.querySelectorAll('{selector}'))"
            f".find((r) => (r.innerText || '').includes({_json(needle)}));"
            "if (!row) return null;"
            "const btn = Array.from(row.querySelectorAll('button[aria-label=\"Action menu\"]'))"
            ".find((b) => b.getClientRects().length);"
            "if (!btn) return null;"
            "const r = btn.getBoundingClientRect();"
            "return {x: r.x + r.width / 2, y: r.y + r.height / 2};"
            "})()"
        )
        for attempt in range(3):
            try:
                self.wait_js(
                    f"(() => {{ const row = Array.from(document.querySelectorAll('{selector}'))"
                    f".find((r) => (r.innerText || '').includes({_json(needle)}));"
                    "return !!(row && row.querySelector('button[aria-label=\"Action menu\"]')); })()",
                    timeout=6,
                )
            except MusicError:
                pass
            if attempt:
                # Re-scroll: the sticky header can cover the button right after page load.
                self.session.evaluate(
                    "((needle) => {"
                    f"const row = Array.from(document.querySelectorAll('{selector}'))"
                    ".find((r) => (r.innerText || '').includes(needle));"
                    "if (row) row.scrollIntoView({block: 'center'});"
                    f"}})({_json(needle)})"
                )
                time.sleep(0.8)
                rect = self.center(
                    "(() => {"
                    f"const row = Array.from(document.querySelectorAll('{selector}'))"
                    f".find((r) => (r.innerText || '').includes({_json(needle)}));"
                    "if (!row) return null;"
                    "const btn = Array.from(row.querySelectorAll('button[aria-label=\"Action menu\"]'))"
                    ".find((b) => b.getClientRects().length);"
                    "if (!btn) return null;"
                    "const r = btn.getBoundingClientRect();"
                    "return {x: r.x + r.width / 2, y: r.y + r.height / 2};"
                    "})()"
                )
                self.click(rect)
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if self.visible_menu_items():
                    return True
                time.sleep(0.25)
        return False

    def row_identity(self, needle: str, *, scope: str = "") -> dict[str, str]:
        """The row's own typed identity (videoId/title) from the renderer's ``data``."""
        selector = _row_selector(scope=scope)
        value = self.session.evaluate(
            "(() => {"
            f"const row = Array.from(document.querySelectorAll('{selector}'))"
            f".find((r) => (r.innerText || '').includes({_json(needle)}));"
            "if (!row) return null;"
            "const data = row.data || {};"
            "const link = row.querySelector('a[href*=\"watch?v=\"]');"
            "const match = link ? (link.getAttribute('href') || '').match(/[?&]v=([A-Za-z0-9_-]{11})/) : null;"
            "return {video_id: data.videoId || (match ? match[1] : ''),"
            " title: ((row.innerText || '').split('\\n')[0] || '').trim()};"
            "})()"
        )
        return value if isinstance(value, dict) else {}

    def visible_menu_items(self) -> list[str]:
        popup = self.session.evaluate(
            "(() => {" f"const pop = Array.from(document.querySelectorAll('{_POPUP_SELECTOR}'))"
            ".find((e) => e.getClientRects().length);"
            "if (!pop) return null;"
            f"return Array.from(pop.querySelectorAll('{_MENU_ITEM_SELECTOR}'))"
            ".map((e) => (e.getAttribute('aria-label') || e.textContent || '').trim());"
            "})()"
        )
        return [str(item) for item in (popup or []) if item]

    def _menu_item_click(self, text: str, *, js: bool) -> bool:
        target = _json(text)
        if js:
            return bool(
                self.session.evaluate(
                    "(() => {"
                    f"const pop = Array.from(document.querySelectorAll('{_POPUP_SELECTOR}'))"
                    ".find((e) => e.getClientRects().length);"
                    "if (!pop) return false;"
                    f"const el = Array.from(pop.querySelectorAll('{_MENU_ITEM_SELECTOR}'))"
                    f".find((x) => ((x.getAttribute('aria-label') || x.textContent || '').trim()) === {target});"
                    "if (!el) return false; el.click(); return true;"
                    "})()"
                )
            )
        rect = self.center(
            "(() => {"
            f"const pop = Array.from(document.querySelectorAll('{_POPUP_SELECTOR}'))"
            ".find((e) => e.getClientRects().length);"
            "if (!pop) return null;"
            f"const el = Array.from(pop.querySelectorAll('{_MENU_ITEM_SELECTOR}'))"
            f".find((x) => ((x.getAttribute('aria-label') || x.textContent || '').trim()) === {target});"
            "if (!el) return null;"
            "const r = el.getBoundingClientRect();"
            "return {x: r.x + r.width / 2, y: r.y + r.height / 2};"
            "})()"
        )
        return self.click(rect)

    def menu_item(self, text: str, *, prefer_js: bool = False) -> bool:
        """Click a menu item by its exact visible label.

        ``prefer_js`` is for navigation items (Edit/Delete playlist, Go to …): their anchor
        is aria-hidden, so a coordinate click can close the menu without activating it
        (measured 2026-10-21); a synthetic click activates the item's own handler.
        """
        order = (True, False) if prefer_js else (False, True)
        for use_js in order:
            if self._menu_item_click(text, js=use_js):
                time.sleep(0.8)
                return True
        return False

    def click_menu_item(self, text: str, *, prefer_js: bool = False) -> bool:
        """Open the menu (if needed) and click *text*; raises with the real items if absent."""
        if text not in self.visible_menu_items():
            raise MusicError(
                UI_CONTROL_NOT_FOUND,
                f"the app's menu has no '{text}' item",
                "The app's UI may have changed. Run `navig music screenshot` and update the plugin.",
                {"wanted": text, "menu_items": self.visible_menu_items()},
            )
        return self.menu_item(text, prefer_js=prefer_js)

    # dialogs ------------------------------------------------------------------

    def dialog(self) -> dict[str, Any] | None:
        value = self.session.evaluate(
            f"""(() => {{
              const dlg = {_VISIBLE_DIALOG_JS};
              if (!dlg) return null;
              return {{
                text: (dlg.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 400),
                buttons: Array.from(dlg.querySelectorAll('button'))
                  .map((b) => ((b.getAttribute('aria-label') || b.textContent || '').trim()))
                  .filter(Boolean),
              }};
            }})()"""
        )
        return value if isinstance(value, dict) else None

    def wait_dialog(self, *, timeout: float | None = None) -> dict[str, Any]:
        deadline = time.monotonic() + float(timeout if timeout is not None else 6.0)
        while time.monotonic() < deadline:
            dlg = self.dialog()
            if dlg:
                return dlg
            time.sleep(0.25)
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the app did not open the expected dialog",
            "Retry once; if the UI changed, screenshot the app and update the plugin.",
            {"url": self.url()},
        )

    def _dialog_button_click(self, name: str, *, js: bool) -> bool:
        target = _json(name)
        if js:
            return bool(
                self.session.evaluate(
                    "(() => {"
                    f"const dlg = {_VISIBLE_DIALOG_JS};"
                    "if (!dlg) return false;"
                    "const el = Array.from(dlg.querySelectorAll('button'))"
                    f".find((b) => ((b.getAttribute('aria-label') || b.textContent || '').trim()) === {target});"
                    "if (!el) return false; el.click(); return true;"
                    "})()"
                )
            )
        rect = self.center(
            "(() => {"
            f"const dlg = {_VISIBLE_DIALOG_JS};"
            "if (!dlg) return null;"
            "const el = Array.from(dlg.querySelectorAll('button'))"
            f".find((b) => ((b.getAttribute('aria-label') || b.textContent || '').trim()) === {target});"
            "if (!el) return null;"
            "const r = el.getBoundingClientRect();"
            "return {x: r.x + r.width / 2, y: r.y + r.height / 2};"
            "})()"
        )
        return self.click(rect)

    def dialog_button(self, name: str, *, prefer_js: bool = False) -> bool:
        """Click a dialog button by aria-label/text (real click, then JS fallback).

        Confirmation buttons (Delete) prefer the synthetic click: the real coordinate can
        land outside a compact dialog button and simply dismiss nothing.
        """
        target = _json(name)
        if prefer_js:
            clicked = self._dialog_button_click(name, js=True)
            if clicked:
                time.sleep(1.0)
                return True
        rect = self.center(
            "(() => {"
            f"const dlg = {_VISIBLE_DIALOG_JS};"
            "if (!dlg) return null;"
            "const el = Array.from(dlg.querySelectorAll('button'))"
            f".find((b) => ((b.getAttribute('aria-label') || b.textContent || '').trim()) === {target});"
            "if (!el) return null;"
            "const r = el.getBoundingClientRect();"
            "return {x: r.x + r.width / 2, y: r.y + r.height / 2};"
            "})()"
        )
        if self.click(rect):
            time.sleep(1.0)
            return True
        clicked = self.js_click(
            "(() => {"
            f"const dlg = {_VISIBLE_DIALOG_JS};"
            "if (!dlg) return false;"
            "const el = Array.from(dlg.querySelectorAll('button'))"
            f".find((b) => ((b.getAttribute('aria-label') || b.textContent || '').trim()) === {target});"
            "if (!el) return false; el.click(); return true;"
            "})()"
        )
        time.sleep(1.0)
        return clicked

    def set_paper_input(self, label: str, value: str) -> None:
        """Fill a Polymer paper-input by its visible label (Title, etc.)."""
        filled = self.session.evaluate(
            f"""(() => {{
              const dlg = {_VISIBLE_DIALOG_JS};
              if (!dlg) return false;
              const paper = Array.from(dlg.querySelectorAll('tp-yt-paper-input'))
                .find((p) => ((p.label || '').toLowerCase()) === {_json(label.lower())});
              if (!paper) return false;
              paper.value = {_json(value)};
              const inner = paper.querySelector('input');
              if (inner) {{
                const setter = Object.getOwnPropertyDescriptor(
                  window.HTMLInputElement.prototype, 'value').set;
                setter.call(inner, {_json(value)});
                inner.dispatchEvent(new Event('input', {{bubbles: true}}));
                inner.dispatchEvent(new Event('change', {{bubbles: true}}));
              }}
              return paper.value === {_json(value)};
            }})()"""
        )
        if not filled:
            raise MusicError(
                UI_CONTROL_NOT_FOUND,
                f"the dialog has no '{label}' field",
                "The app's dialog changed; screenshot it and update the plugin.",
                {"dialog": self.dialog()},
            )

    def wait_dialog_closed(self, *, timeout: float = 6.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.dialog():
                return True
            time.sleep(0.25)
        return False


# ── high-level writes (each returns observed evidence) ────────────────────────


def set_library_saved(
    session: cdpmod.CDPSession,
    *,
    page_url: str,
    expect: str,
    saved: bool,
) -> dict[str, Any]:
    """Save/remove an album or playlist from the library and verify ``aria-pressed``."""
    ui = UI(session)
    ui.go(page_url, expect=expect)
    ui.wait_js("!!document.querySelector('button')", timeout=10)
    time.sleep(0.6)
    # The rendered control shows the ACTION: "Remove from library" means it is saved.
    wanted = "Remove from library" if saved else "Save to library"
    current = _library_button(ui)
    if current is None:
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the app's header has no Save-to-library control on this page",
            "Artists use Subscribe, not Save to library. Retry with --type album or playlist.",
            {"url": ui.url()},
        )
    if current["aria"] == wanted:
        return {
            "action": "saved" if saved else "unsaved",
            "changed": False,
            "before": current,
            "after": current,
            "verification": {"observed": "already in the requested state", "url": ui.url()},
        }
    rect = _library_button_rect(ui, current["aria"])
    ui.click(rect)
    deadline = time.monotonic() + 8.0
    after = current
    while time.monotonic() < deadline:
        after = _library_button(ui) or after
        if after["aria"] == wanted and after.get("pressed") == ("true" if saved else "false"):
            return {
                "action": "saved" if saved else "unsaved",
                "changed": True,
                "before": current,
                "after": after,
                "verification": {
                    "observed": f"header control is now '{wanted}'",
                    "aria_pressed": after.get("pressed"),
                    "url": ui.url(),
                },
            }
        time.sleep(0.3)
    raise MusicError(
        VERIFICATION_FAILED,
        f"the app did not report the {'save' if saved else 'unsave'}",
        "Re-read the page with `navig music screenshot`; retry once, then restart the app.",
        {"before": current, "after": after, "wanted": wanted},
    )


def _library_button(ui: UI) -> dict[str, Any] | None:
    value = ui.session.evaluate(
        "(() => {"
        "const b = Array.from(document.querySelectorAll('button'))"
        ".find((x) => /^(save to library|remove from library)$/i.test("
        "(x.getAttribute('aria-label') || '').trim()));"
        "if (!b) return null;"
        "return {aria: b.getAttribute('aria-label'),"
        " pressed: b.getAttribute('aria-pressed')};"
        "})()"
    )
    return value if isinstance(value, dict) else None


def _library_button_rect(ui: UI, aria: str) -> dict[str, float] | None:
    return ui.center(
        "(() => {"
        "const b = Array.from(document.querySelectorAll('button'))"
        f".find((x) => (x.getAttribute('aria-label') || '').trim() === {_json(aria)});"
        "if (!b) return null;"
        "const r = b.getBoundingClientRect();"
        "return {x: r.x + r.width / 2, y: r.y + r.height / 2};"
        "})()"
    )


def create_playlist(session: cdpmod.CDPSession, name: str) -> dict[str, Any]:
    """Create a playlist through Library → New playlist and verify the row exists."""
    ui = UI(session)
    ui.go(LIBRARY_PLAYLISTS, expect="/library/playlists")
    ui.wait_js("document.querySelector('button[aria-label=\"New playlist\"]') !== null")
    rect = ui.center(
        "(() => {const b = document.querySelector('button[aria-label=\"New playlist\"]');"
        "if (!b) return null; const r = b.getBoundingClientRect();"
        "return {x: r.x + r.width / 2, y: r.y + r.height / 2};})()"
    )
    ui.click(rect)
    ui.wait_dialog()
    ui.set_paper_input("Title", name)
    ui.dialog_button("Create")
    rows = ui.wait_rows(lambda current: any(name.lower() in row.lower() for row in current))
    return {
        "name": name,
        "changed": True,
        "rows": rows[:20],
        "verification": {"observed": f"library lists a playlist matching {name!r}"},
    }


def edit_playlist(
    session: cdpmod.CDPSession, current_name: str, new_name: str
) -> dict[str, Any]:
    """Rename a playlist through its row menu → Edit playlist → Save."""
    ui = UI(session)
    ui.go(LIBRARY_PLAYLISTS, expect="/library/playlists")
    ui.wait_js(f"document.querySelectorAll('{ROW_SELECTOR}').length > 0")
    if not ui.open_row_menu(current_name):
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            f"no library playlist matching {current_name!r}",
            "Run `navig music playlists` to see the library rows.",
            {"rows": ui.rows()[:20]},
        )
    ui.click_menu_item("Edit playlist", prefer_js=True)
    ui.wait_dialog()
    ui.set_paper_input("Title", new_name)
    ui.dialog_button("Save")
    ui.wait_dialog_closed()
    ui.reload()
    ui.wait_rows(lambda current: any(new_name.lower() in row.lower() for row in current))
    return {
        "from": current_name,
        "to": new_name,
        "changed": True,
        "verification": {"observed": f"library row renamed to {new_name!r}"},
    }


def delete_playlist(
    session: cdpmod.CDPSession, name: str, *, confirm: bool
) -> dict[str, Any]:
    """Delete a playlist behind an explicit confirmation, then verify its row is gone."""
    if not confirm:
        raise MusicError(
            DESTRUCTIVE_CONFIRMATION_REQUIRED,
            f"deleting playlist {name!r} removes it permanently",
            "Re-run with --yes to confirm.",
        )
    ui = UI(session)
    ui.go(LIBRARY_PLAYLISTS, expect="/library/playlists")
    ui.wait_js(f"document.querySelectorAll('{ROW_SELECTOR}').length > 0")
    if not ui.open_row_menu(name):
        raise MusicError(
            UI_CONTROL_NOT_FOUND, f"no library playlist matching {name!r}", "", {"rows": ui.rows()[:20]}
        )
    ui.click_menu_item("Delete playlist", prefer_js=True)
    dialog = ui.wait_dialog()
    if "Delete" not in dialog.get("buttons", []):
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the delete confirmation has no Delete button",
            "",
            {"dialog": dialog},
        )
    ui.dialog_button("Delete", prefer_js=True)
    ui.wait_dialog_closed()
    rows = ui.wait_rows(lambda current: not any(name.lower() in row.lower() for row in current))
    return {
        "deleted": name,
        "rows": rows[:20],
        "verification": {"observed": f"no library row matches {name!r}"},
    }


def delete_upload(
    session: cdpmod.CDPSession, title: str, *, confirm: bool
) -> dict[str, Any]:
    """Delete an uploaded album/song from Library → Uploads (destructive, confirmed)."""
    if not confirm:
        raise MusicError(
            DESTRUCTIVE_CONFIRMATION_REQUIRED,
            f"deleting upload {title!r} removes it from the library permanently",
            "Re-run with --yes to confirm.",
        )
    ui = UI(session)
    ui.go(UPLOADS, expect="/library/uploads")
    ui.wait_js(f"document.querySelectorAll('{ROW_SELECTOR}').length > 0")
    if not ui.open_row_menu(title):
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            f"no upload matching {title!r}",
            "Run `navig music library --uploads` to see uploaded rows.",
            {"rows": ui.rows()[:20]},
        )
    items = ui.visible_menu_items()
    delete_label = next(
        (item for item in items if item.lower() in {"delete album", "delete song"}), ""
    )
    if not delete_label:
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the upload menu has no delete action",
            "",
            {"menu_items": items},
        )
    ui.click_menu_item(delete_label)
    ui.wait_dialog()
    ui.dialog_button("Delete", prefer_js=True)
    ui.wait_dialog_closed()
    rows = ui.wait_rows(lambda current: not any(title.lower() in row.lower() for row in current))
    return {
        "deleted": title,
        "rows": rows[:20],
        "verification": {"observed": f"no upload row matches {title!r}"},
    }


def upload_rows(session: cdpmod.CDPSession) -> list[str]:
    ui = UI(session)
    ui.go(UPLOADS, expect="/library/uploads")
    ui.wait_js(f"document.querySelectorAll('{ROW_SELECTOR}').length > 0")
    return ui.rows()


def queue_play_next_from_page(
    session: cdpmod.CDPSession,
    *,
    page_url: str,
    expect: str,
    needle: str,
) -> dict[str, Any]:
    """Open a page, find a row and click its 'Play next' menu item."""
    ui = UI(session)
    ui.go(page_url, expect=expect)
    ui.wait_js(f"document.querySelectorAll('{_row_selector()}').length > 0", timeout=20)
    identity = ui.row_identity(needle)
    if not ui.open_row_menu(needle):
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            f"no row matching {needle!r} on {ui.url()}",
            "Pass a title that is visible on that page.",
            {"rows": ui.rows()[:20]},
        )
    items = ui.visible_menu_items()
    wanted = "Play next" if "Play next" in items else ("Add to queue" if "Add to queue" in items else "")
    if not wanted:
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the row menu has neither 'Play next' nor 'Add to queue'",
            "",
            {"menu_items": items},
        )
    ui.click_menu_item(wanted)
    return {
        "action": wanted,
        "row": needle,
        "row_video_id": identity.get("video_id", ""),
        "row_title": identity.get("title", needle),
        "menu_items": items,
        "url": ui.url(),
    }


def queue_remove_current(session: cdpmod.CDPSession) -> dict[str, Any]:
    """Remove the currently playing entry from the queue via the player menu."""
    ui = UI(session)
    rect = ui.center(
        "(() => {"
        "const bar = document.querySelector('ytmusic-player-bar');"
        "if (!bar) return null;"
        "const btns = Array.from(bar.querySelectorAll('button[aria-label=\"Action menu\"]'))"
        ".filter((b) => b.getClientRects().length);"
        "if (!btns.length) return null;"
        "const b = btns[btns.length - 1];"
        "const r = b.getBoundingClientRect();"
        "return {x: r.x + r.width / 2, y: r.y + r.height / 2};"
        "})()"
    )
    if not ui.click(rect):
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the player bar has no action menu",
            "Play something first (`navig music play …`).",
            {"url": ui.url()},
        )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not ui.visible_menu_items():
        time.sleep(0.2)
    ui.click_menu_item("Remove from queue")
    return {"action": "Remove from queue", "url": ui.url()}


def save_current_track_to_playlist(
    session: cdpmod.CDPSession, playlist_name: str
) -> dict[str, Any]:
    """Player menu → Save to playlist → pick the playlist (selection saves immediately)."""
    ui = UI(session)
    rect = ui.center(
        "(() => {"
        "const bar = document.querySelector('ytmusic-player-bar');"
        "if (!bar) return null;"
        "const btns = Array.from(bar.querySelectorAll('button[aria-label=\"Action menu\"]'))"
        ".filter((b) => b.getClientRects().length);"
        "if (!btns.length) return null;"
        "const b = btns[btns.length - 1];"
        "const r = b.getBoundingClientRect();"
        "return {x: r.x + r.width / 2, y: r.y + r.height / 2};"
        "})()"
    )
    if not ui.click(rect):
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the player bar has no action menu",
            "Play something first (`navig music play …`).",
            {"url": ui.url()},
        )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not ui.visible_menu_items():
        time.sleep(0.2)
    items = ui.visible_menu_items()
    if "Save to playlist" not in items:
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the player menu has no 'Save to playlist' (no playback context?)",
            "Start playback, then retry. The menu only offers it while a track is loaded.",
            {"menu_items": items},
        )
    ui.click_menu_item("Save to playlist")
    dialog = ui.wait_dialog()
    _ = dialog
    option = ui.center(
        "(() => {"
        f"const dlg = {_VISIBLE_DIALOG_JS};"
        "if (!dlg) return null;"
        "const opt = Array.from(dlg.querySelectorAll('button, ytmusic-playlist-add-to-option-renderer'))"
        f".find((b) => ((b.getAttribute('aria-label') || b.textContent || '').toLowerCase())"
        f".includes({_json(playlist_name.lower())}));"
        "if (!opt) return null;"
        "opt.scrollIntoView({block: 'center'});"
        "const r = opt.getBoundingClientRect();"
        "return {x: r.x + r.width / 2, y: r.y + r.height / 2};"
        "})()"
    )
    if not ui.click(option):
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            f"the playlist chooser has no option matching {playlist_name!r}",
            "Check the playlist name with `navig music playlists`.",
            {"dialog": ui.dialog()},
        )
    ui.wait_dialog_closed(timeout=8.0)
    return {"action": "Save to playlist", "playlist": playlist_name, "url": ui.url()}


def remove_track_from_playlist(
    session: cdpmod.CDPSession,
    *,
    playlist_id: str,
    track_title: str,
) -> dict[str, Any]:
    """Playlist page → row menu → 'Remove from playlist', verified by the row disappearing."""
    ui = UI(session)
    ui.go_endpoint(
        {"browseEndpoint": {"browseId": "VL" + playlist_id}},
        expect=playlist_id,
        expect_path="/playlist",
    )
    ui.wait_js(
        f"document.querySelectorAll('{_row_selector(scope=PLAYLIST_ROW_SCOPE)}').length > 0",
        timeout=20,
    )
    if not ui.open_row_menu(track_title, scope=PLAYLIST_ROW_SCOPE):
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            f"the playlist has no track row matching {track_title!r}",
            "Pass a title that is in the playlist.",
            {"playlist_id": playlist_id, "rows": ui.rows()[:20]},
        )
    items = ui.visible_menu_items()
    removal = next(
        (item for item in items if item.lower() == "remove from playlist"),
        "",
    )
    if not removal:
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the playlist row menu has no 'Remove from playlist'",
            "",
            {"menu_items": items},
        )
    ui.click_menu_item(removal)
    time.sleep(1.5)  # the playlist editor commits asynchronously
    ui.reload()
    rows = ui.wait_rows(
        lambda current: not any(track_title.lower() in row.lower() for row in current),
        timeout=15,
        scope=PLAYLIST_ROW_SCOPE,
    )
    return {
        "removed": track_title,
        "playlist_id": playlist_id,
        "rows": rows[:20],
        "verification": {"observed": f"no playlist row matches {track_title!r}"},
    }


def playlist_track_rows(
    session: cdpmod.CDPSession, *, playlist_id: str
) -> list[str]:
    ui = UI(session)
    ui.go_endpoint(
        {"browseEndpoint": {"browseId": "VL" + playlist_id}},
        expect=playlist_id,
        expect_path="/playlist",
    )
    ui.wait_js(
        f"document.querySelectorAll('{_row_selector(scope=PLAYLIST_ROW_SCOPE)}').length > 0",
        timeout=20,
    )
    # The playlist editor updates server-side; the rendered shelf can keep the old rows
    # until the page is reloaded (measured: add succeeded, verification read the old list).
    ui.reload()
    return ui.rows(scope=PLAYLIST_ROW_SCOPE)


def _first(items: Iterable[str]) -> str:  # pragma: no cover - convenience
    return next(iter(items), "")
