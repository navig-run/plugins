"""The session: attach to the app over CDP, ask, read the answer, change the model.

Sync Playwright on purpose. A CLI call and an MCP tool call are both one-shot and
synchronous; a background event loop buys nothing and costs a class of bugs (the engine's
async session manager exists because it keeps a page alive *between* calls — this does not).

Two rules this file exists to hold:

* **Never close the app.** ``connect_over_cdp`` + ``browser.close()`` can take the window
  down with it, so ``close()`` stops the Playwright driver and leaves the app running.
* **Never claim an answer early.** "The answer is finished" is composer idle + the answer
  node's text stopped changing for ``settle`` seconds — not "some text appeared".
"""

from __future__ import annotations

import sys
import re
import time
from pathlib import Path
from typing import Any

from . import app as appmod
from . import dom, registry
from . import threads as threads_mod
from .extract import answer_payload, clean_text, current_model, find_model, is_mojibake, model_rows

#: How often the poll reads the page. Fast enough to see the settle window, cheap because
#: the snapshot avoids layout (``textContent``, not ``innerText``).
POLL_S = 0.25

#: The answer text must be unchanged for this long before we call the turn done.
SETTLE_S = 1.2

#: How long a click/wait inside the page may take before Playwright gives up.
ACTION_TIMEOUT_MS = 8000

#: Auxiliary windows the app opens (voice, taskbar, app bar). Never a chat target.
_AUX_PAGES = ("taskbar.html", "appbar.html", "voice.html", "fullscreen-notice.html")


class DriverError(RuntimeError):
    """A failure a human can act on: ``str(exc)`` is the message, ``hint`` the next step."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


def _is_aux(url: str) -> bool:
    return any(part in url for part in _AUX_PAGES)


def page_rank(url: str, has_composer: bool) -> tuple[int, int]:
    """Order the app's windows best-first. Pure, so the ranking is testable without an app.

    Composer beats no composer (a window that can take a question is the one to use). Then a
    real conversation beats the bare composer route, which beats a route the app is showing an
    error on — the app can leave ``/search/`` wedged ("Internal Error") while another window is
    perfectly usable.
    """
    if not has_composer:
        url_rank = 3
    elif "/search/" in url and len(url.split("/search/")[-1]) > 8:
        url_rank = 0
    elif "/search/" in url:
        url_rank = 1
    else:
        url_rank = 2
    return (0 if has_composer else 1, url_rank)


def select_all_key() -> str:
    """The platform's Select All chord: on macOS Control+A only moves to line start,
    so clearing a draft with it would merge the draft into the next question."""
    return "Meta+A" if sys.platform == "darwin" else "Control+A"


class Driver:
    """One attach-act-detach session against the running app."""

    def __init__(
        self,
        port: int | None = None,
        *,
        timeout: float = 180.0,
        settle: float = SETTLE_S,
    ) -> None:
        self.port = port or appmod.find_port()
        self.timeout = float(timeout)
        self.settle = float(settle)
        self._pw = None
        self._browser = None
        self._page = None

    # ── lifecycle ────────────────────────────────────────────────────

    def __enter__(self) -> Driver:
        return self.attach()

    def __exit__(self, *exc: object) -> None:
        self.close()

    def attach(self) -> Driver:
        if not self.port and appmod.autostart_enabled() and not appmod.is_running():
            started = appmod.launch()
            if started.get("ok"):
                self.port = started["port"]
                appmod.wait_for_window(self.port)
            else:
                raise DriverError(
                    f"Perplexity could not be started: {started.get('error')}",
                    str(started.get("hint") or "Run `navig perplexity attach`."),
                )
        if not self.port:
            status = appmod.status()
            raise DriverError(
                "Perplexity is not attachable over CDP"
                + (f" ({status['state']})" if status.get("state") else ""),
                status.get("hint") or "Run `navig perplexity attach`.",
            )
        try:
            from playwright.sync_api import sync_playwright  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise DriverError(
                "playwright is required to drive the app, and this interpreter does not "
                f"have it ({sys.executable})",
                f"Install it into the Python that runs navig: '{sys.executable}' -m pip install playwright",
            ) from exc

        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.port}")
        except Exception as exc:  # noqa: BLE001 - every failure is "cannot attach"
            self.close()
            raise DriverError(
                f"could not attach to the app on port {self.port}: {exc}",
                "Is the app still open? `navig perplexity status` says what it sees.",
            ) from exc
        return self

    def close(self) -> None:
        """Disconnect. The app keeps running — see the module docstring."""
        self._page = None
        self._browser = None
        if self._pw is not None:
            try:
                self._pw.stop()  # closes the WebSocket, not the app
            except Exception:  # noqa: BLE001 - best effort on a dying connection
                pass
            self._pw = None

    # ── page selection ───────────────────────────────────────────────

    @property
    def page(self):
        if self._page is None:
            self._page = self._chat_page()
        return self._page

    def _pages(self) -> list[Any]:
        pages: list[Any] = []
        for ctx in self._browser.contexts if self._browser else []:
            pages.extend(ctx.pages)
        return pages

    def _chat_page(self):
        """The window that can actually take a question.

        A URL that *looks* like a chat is not enough: the app can leave a conversation route
        showing "Internal Error" while the main window is fine, and the taskbar/voice windows
        carry their own decorative composer. So the candidates are probed for the composer
        first, ranked, and each is tried in turn (a route the app has wedged is skipped, not
        waited on forever).
        """
        pages = [p for p in self._pages() if not _is_aux(p.url or "")]
        if not pages:
            raise DriverError("the app has no window to drive", "Open Perplexity and try again.")

        ranked = sorted(pages, key=lambda p: page_rank(p.url or "", self._has_composer(p)))
        errors: list[str] = []
        for page in ranked:
            try:
                page.set_default_timeout(ACTION_TIMEOUT_MS)
                self._ensure_composer(page)
                return page
            except DriverError as exc:
                errors.append(f"{page.url}: {exc}")
        raise DriverError(
            "no window of the app can take a question",
            " | ".join(errors[:3]) if errors else "Open a chat in Perplexity.",
        )

    def _has_composer(self, page) -> bool:
        try:
            return page.query_selector(dom.ASK_INPUT) is not None
        except Exception:  # noqa: BLE001 - a navigation in flight invalidates the handle
            return False

    def _ensure_composer(self, page, wait_s: float = 8.0) -> None:
        """Wait for the composer; open a fresh chat if the window is on some other screen."""
        if self._wait_for(page, dom.ASK_INPUT, wait_s=2.0):
            return
        try:
            page.goto(dom.NEW_CHAT_URL, wait_until="domcontentloaded", timeout=10000)
        except Exception:  # noqa: BLE001 - a SPA route change may reject; the poll decides
            pass
        if not self._wait_for(page, dom.ASK_INPUT, wait_s=wait_s):
            raise DriverError(
                "the app's composer never appeared",
                "Open a chat in Perplexity (the window may be showing a modal).",
            )

    def _wait_for(self, page, selector: str, wait_s: float) -> bool:
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            try:
                if page.query_selector(selector) is not None:
                    return True
            except Exception:  # noqa: BLE001 - a navigation in flight invalidates the handle
                pass
            time.sleep(POLL_S)
        return False

    # ── reads ────────────────────────────────────────────────────────

    def snapshot(self) -> dict[str, Any]:
        return self.page.evaluate(dom.SNAPSHOT)

    def status(self) -> dict[str, Any]:
        snap = self.snapshot()
        return {
            "ok": bool(snap.get("ready")),
            "ready": bool(snap.get("ready")),
            "port": self.port,
            "url": snap.get("url", ""),
            "thread": snap.get("thread", ""),
            "model": snap.get("model") or "",
            "questions": snap.get("questions", 0),
            "answers": snap.get("answers", 0),
            "busy": not snap.get("idle", True),
            "composer_chars": snap.get("composerChars", 0),
        }

    def models(self) -> dict[str, Any]:
        """List the model picker's entries, with the capability traits routing uses."""
        rows, opened = self._open_model_menu()
        try:
            caps = registry.build(rows)
            return {
                "ok": bool(rows),
                "current": current_model(rows),
                "models": [r for r in rows if not r["gated"]],
                "gated": [r["label"] for r in rows if r["gated"]],
                "capabilities": [c.as_dict() for c in caps],
                "error": "" if rows else "the model menu opened but listed nothing",
            }
        finally:
            self._close_model_menu(opened)

    # ── target state: mode, thread, verification ─────────────────────

    def mode(self) -> str:
        """The composer's mode, read from the chip the app itself shows.

        The composer carries a mode chip ("Search", "Deep research", "Learn step by step",
        "Computer"); reading the chip works whether the tools menu is open or closed, which the
        radio state alone does not.
        """
        try:
            chip = str(self.page.evaluate(dom.MODE_CHIP) or "").strip().lower()
        except Exception:  # noqa: BLE001 - an unreadable mode is "unknown", never a guess
            chip = ""
        for name, label in (("research", "deep research"), ("learn", "learn step by step"),
                            ("computer", "computer"), ("search", "search")):
            if chip.startswith(label):
                return name
        if chip:
            return chip
        try:
            snap = self.page.evaluate(dom.READ_MODE)
        except Exception:  # noqa: BLE001
            return "unknown"
        return str(snap.get("mode") or "unknown")

    def set_mode(self, mode: str) -> dict[str, Any]:
        """Switch the composer's mode and confirm what the UI reports afterwards."""
        wanted = (mode or "search").strip().lower()
        if wanted == "research":
            return self._set_research_mode()
        if wanted in ("learn", "council"):
            return self._set_tools_mode(wanted)
        if wanted not in ("search", "computer"):
            raise DriverError(
                f"mode {wanted!r} is not a composer mode in this build",
                "this build exposes search, research, learn and computer; "
                "model council is gated on this account",
            )
        # Search and Computer are the only modes that share the toggle: make sure a tools-menu
        # radio (Deep research / Learn) is not still selected, or the toggle would be cosmetic.
        self._clear_tools_modes()
        marked = self.page.evaluate(dom.MARK_MODE_BUTTON, wanted)
        if not marked.get("ok"):
            raise DriverError(marked.get("error") or f"no {wanted} button in the composer")
        if marked.get("pressed"):
            return {"ok": True, "mode": wanted, "changed": False}
        self.page.click('[data-navig-mode="1"]')
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if self.mode() == wanted:
                return {"ok": True, "mode": wanted, "changed": True}
            time.sleep(POLL_S)
        raise DriverError(
            f"clicked {wanted} but the composer still reports {self.mode()!r}",
            "the mode toggle changed shape; `navig perplexity selftest` names the broken anchor",
        )

    def _set_research_mode(self) -> dict[str, Any]:
        """Deep Research: a tools-menu radio in this build (the in-conversation menu also has it)."""
        radio = self._set_tools_radio("Deep research")
        if radio.get("ok"):
            return {"ok": True, "mode": "research", "changed": True}
        opened = self.page.evaluate(dom.MARK_MODE_CHEVRON)
        if not opened.get("ok"):
            raise DriverError(
                str(radio.get("error") or "no tools menu on this screen"),
                "Deep Research needs an open chat; `navig perplexity status` shows the window",
            )
        self.page.click('[data-navig-mode-open="1"]')
        time.sleep(0.6)
        try:
            marked = self.page.evaluate(dom.MARK_MODE_ITEM, "Deep Research")
            if not marked.get("ok"):
                raise DriverError("the mode menu has no 'Deep Research' entry")
            if marked.get("disabled"):
                raise DriverError(
                    "'Deep Research' is disabled on this account",
                    "the plan may not include it, or a quota is exhausted",
                )
            self.page.click('[data-navig-mode-item="1"]')
            time.sleep(1.4)
            if self.mode() != "research":
                raise DriverError(
                    "clicked Deep Research but the app does not show it active",
                    str(self.mode()),
                )
            return {"ok": True, "mode": "research", "changed": True}
        finally:
            for attr in ("data-navig-mode-item", "data-navig-mode-open"):
                try:
                    self.page.evaluate(
                        f"() => document.querySelectorAll('[{attr}]')"
                        f".forEach((el) => el.removeAttribute('{attr}'))"
                    )
                except Exception:  # noqa: BLE001
                    pass

    # ── the tools menu: modes, connectors, attachments ───────────────

    def _open_tools_menu(self) -> dict[str, Any]:
        """Open the composer's "Add files or tools" menu, retrying while the page settles."""
        deadline = time.monotonic() + 6.0
        marked: dict[str, Any] = {}
        while time.monotonic() < deadline:
            marked = self.page.evaluate(dom.MARK_TOOLS_MENU)
            if marked.get("ok"):
                break
            time.sleep(POLL_S)
        if not marked.get("ok"):
            raise DriverError(
                marked.get("error") or "no tools menu in the composer",
                "open a chat so the composer is visible",
            )
        self.page.click('[data-navig-tools="1"]', force=True)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            state = self.page.evaluate(dom.TOOLS_ITEMS)
            if state.get("open"):
                return state
            time.sleep(POLL_S)
        raise DriverError("clicked the tools menu but it did not open")

    def _close_tools_menu(self) -> None:
        try:
            self.page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001 - a closed menu is not an error
            pass
        time.sleep(0.2)

    def tools_menu_items(self) -> list[dict[str, Any]]:
        """Every entry the composer's tools menu exposes, with its role and checked state."""
        try:
            return list(self._open_tools_menu().get("items") or [])
        finally:
            self._close_tools_menu()

    def _set_tools_radio(self, label: str) -> dict[str, Any]:
        """Select one tools-menu radio (Deep research / Learn step by step) and verify it."""
        try:
            self._open_tools_menu()
            marked = self.page.evaluate(dom.MARK_TOOLS_ITEM, label)
            if not marked.get("ok"):
                return {"ok": False, "error": str(marked.get("error") or "no such entry")}
            if marked.get("role") != "menuitemradio":
                return {
                    "ok": False,
                    "error": f"{label!r} is a {marked.get('role')}, not a selectable mode",
                    "labels": marked.get("labels") or [],
                }
            if marked.get("disabled"):
                return {"ok": False, "error": f"{label!r} is disabled on this account"}
            self.page.click('[data-navig-tools-item="1"]', force=True)
            time.sleep(0.5)
        finally:
            self._close_tools_menu()
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            items = self.tools_menu_items()
            hit = next((i for i in items
                        if str(i.get("text") or "").strip().lower().startswith(label.lower())), None)
            if hit and hit.get("checked") == "true":
                return {"ok": True, "label": hit.get("text"), "mode": label.lower()}
            time.sleep(POLL_S)
        return {"ok": False, "error": f"clicked {label!r} but the app does not report it checked"}

    def _set_tools_mode(self, mode: str) -> dict[str, Any]:
        """Learn step by step is a radio; Model council is gated (present, not selectable)."""
        if mode == "learn":
            result = self._set_tools_radio("Learn step by step")
            if not result.get("ok"):
                raise DriverError(
                    str(result.get("error") or "could not select Learn step by step"),
                    "`navig perplexity capabilities` shows what this build exposes",
                )
            return {"ok": True, "mode": "learn", "changed": True}
        items = self.tools_menu_items()
        council = next((i for i in items if "council" in str(i.get("text") or "").lower()), None)
        if council is None:
            raise DriverError(
                "this build does not list Model council in the composer",
                "`navig perplexity capabilities` reports the modes it did find",
            )
        if council.get("role") != "menuitemradio":
            raise DriverError(
                f"{council.get('text')!r} cannot be selected on this account "
                f"(the menu shows it as a {council.get('role')} with no radio state)",
                "it is plan-gated; Deep research and Learn step by step are selectable",
            )
        raise DriverError(f"{council.get('text')!r} is present but not selectable")

    def _clear_tools_modes(self) -> None:
        """Put Search back if a tools-menu radio is active, so the composer toggle is truthful."""
        try:
            items = self.tools_menu_items()
        except DriverError:
            return
        active = [i for i in items
                  if i.get("role") == "menuitemradio" and i.get("checked") == "true"
                  and str(i.get("text") or "").strip().lower() != "search"]
        for item in active:
            try:
                self._set_tools_radio(str(item.get("text") or ""))
            except DriverError:
                continue

    def connectors(self) -> list[dict[str, Any]]:
        """The connector toggles the composer exposes as checkboxes (home composer only)."""
        return [item for item in self.tools_menu_items()
                if item.get("role") == "menuitemcheckbox"]

    def set_connectors(self, names: list[str]) -> dict[str, Any]:
        """Toggle connectors for the next request and verify each one is checked.

        Only in-app checkboxes are supported: the plain menu items (Google Drive, OneDrive, …)
        start an authorization flow, which is the operator's decision, never an agent's.
        """
        wanted = [name.strip() for name in names if name and name.strip()]
        if not wanted:
            return {"ok": True, "applied": [], "previous": {}}
        try:
            state = self._open_tools_menu()
            items = list(state.get("items") or [])
            previous: dict[str, bool] = {}
            applied: list[str] = []
            for name in wanted:
                hit = next((i for i in items
                            if str(i.get("text") or "").strip().lower() == name.lower()
                            or str(i.get("text") or "").strip().lower().startswith(name.lower())), None)
                if hit is None:
                    available = ", ".join(str(i.get("text")) for i in items
                                          if i.get("role") == "menuitemcheckbox")
                    if not available:
                        raise DriverError(
                            "this composer has no connector toggles",
                            "connectors are toggled in the HOME composer only — a continued "
                            "conversation collapses the menu to upload/connectors/projects; "
                            "start a new conversation (--new) to use one",
                        )
                    raise DriverError(
                        f"no connector named {name!r}",
                        f"available connectors: {available}",
                    )
                if hit.get("role") != "menuitemcheckbox":
                    raise DriverError(
                        f"{hit.get('text')!r} is an authorization flow, not a toggle",
                        "connect external drives in the app (Manage Connectors); "
                        "NAVIG only toggles already-authorized connectors",
                    )
                if hit.get("disabled"):
                    raise DriverError(f"{hit.get('text')!r} is disabled on this account")
                previous[str(hit.get("text"))] = hit.get("checked") == "true"
                marked = self.page.evaluate(dom.MARK_TOOLS_ITEM, str(hit.get("text")))
                if not marked.get("ok"):
                    raise DriverError(f"could not mark {hit.get('text')!r}")
                self.page.click('[data-navig-tools-item="1"]', force=True)
                applied.append(str(hit.get("text")))
                time.sleep(0.4)
                items = list(self.page.evaluate(dom.TOOLS_ITEMS).get("items") or items)
        finally:
            self._close_tools_menu()
        # Verify: reopen and read what the app now reports.
        after = {str(i.get("text")): i.get("checked") for i in self.connectors()}
        missing = [name for name in applied if after.get(name) != "true"]
        if missing:
            raise DriverError(
                f"the app does not report {missing} as active",
                "the connector may need authorization in the app",
            )
        return {"ok": True, "applied": applied, "previous": previous}

    def restore_connectors(self, previous: dict[str, bool]) -> None:
        """Put the account's connector state back after a request."""
        try:
            items = {str(i.get("text")): i for i in self.connectors()}
            for name, was_on in (previous or {}).items():
                if was_on or name not in items:
                    continue
                if items[name].get("checked") != "true":
                    continue
                self._set_connector_checkbox(name, False)
        except DriverError:
            return

    def _set_connector_checkbox(self, name: str, on: bool) -> None:
        try:
            self._open_tools_menu()
            marked = self.page.evaluate(dom.MARK_TOOLS_ITEM, name)
            if not marked.get("ok"):
                return
            if (marked.get("checked") == "true") == on:
                return
            self.page.click('[data-navig-tools-item="1"]', force=True)
            time.sleep(0.3)
        finally:
            self._close_tools_menu()

    def attach_files(self, paths: list[str]) -> dict[str, Any]:
        """Attach local files to the draft through the composer's upload entry."""
        wanted = [str(p) for p in paths if p]
        if not wanted:
            return {"ok": True, "files": []}
        missing = [p for p in wanted if not Path(p).expanduser().exists()]
        if missing:
            raise DriverError(
                f"no such file to attach: {missing}",
                "a relative path resolves against the directory you ran navig from",
            )
        # The app binds the upload entry to Ctrl+U. Try the shortcut first: it works from the
        # home composer and inside a conversation, where the tools menu collapses to a different
        # set of entries and a click can miss the chooser entirely.
        chooser = None
        try:
            with self.page.expect_file_chooser(timeout=6000) as opened:
                self.page.keyboard.press("Control+U")
            chooser = opened
        except Exception:  # noqa: BLE001 - fall back to the menu entry
            chooser = None
        if chooser is None:
            try:
                self._open_tools_menu()
                marked = self.page.evaluate(dom.MARK_TOOLS_ITEM, "Upload files or images")
                if not marked.get("ok"):
                    raise DriverError(
                        marked.get("error") or "the tools menu has no upload entry",
                        str(marked.get("labels")),
                    )
                with self.page.expect_file_chooser(timeout=8000) as opened:
                    self.page.click('[data-navig-tools-item="1"]', force=True)
                chooser = opened
            except Exception as exc:  # noqa: BLE001 - a missing chooser is an actionable error
                raise DriverError(
                    f"the app did not open a file chooser: {str(exc).splitlines()[0][:120]}",
                    "click the composer, then retry; the upload entry is Ctrl+U",
                ) from exc
            finally:
                self._close_tools_menu()
        try:
            chooser.value.set_files([str(Path(p).expanduser()) for p in wanted])
        except Exception as exc:  # noqa: BLE001
            raise DriverError(
                f"could not hand the file to the app: {str(exc).splitlines()[0][:120]}"
            ) from exc
        names = [Path(p).name for p in wanted]
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            text = " ".join(self.page.evaluate(dom.ATTACHMENTS))
            if all(name.lower() in text.lower() for name in names):
                return {"ok": True, "files": names}
            time.sleep(POLL_S)
        raise DriverError(
            f"selected {names} but the composer does not show them attached",
            "the app may have rejected a file type; check the window",
        )

    def capability_probe(self, *, home: bool = True) -> dict[str, Any]:
        """Read the composer's discoverable controls — no prompt, no state change.

        The composer's menu is context-dependent: on the home page it lists the modes and the
        connector toggles; inside a conversation it collapses to upload/connectors/projects. The
        full picture therefore needs the home composer, which this navigates to and leaves there.
        """
        if home and not self.page.url.rstrip("/").endswith("perplexity.localhost"):
            self.page.goto("http://perplexity.localhost/", wait_until="domcontentloaded")
            # The composer mounts before its controls do; wait for the control itself.
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                if self.page.evaluate(dom.MARK_TOOLS_MENU).get("ok"):
                    break
                time.sleep(POLL_S)
            try:
                self.page.evaluate(
                    "() => document.querySelectorAll('[data-navig-tools]')"
                    ".forEach((el) => el.removeAttribute('data-navig-tools'))"
                )
            except Exception:  # noqa: BLE001
                pass
        items = self.tools_menu_items()
        computer = self.page.evaluate(dom.MARK_MODE_BUTTON, "computer")
        for attr in ("data-navig-mode",):
            try:
                self.page.evaluate(
                    f"() => document.querySelectorAll('[{attr}]')"
                    f".forEach((el) => el.removeAttribute('{attr}'))"
                )
            except Exception:  # noqa: BLE001
                pass
        return {
            "modes": [
                {"text": str(i.get("text")), "role": i.get("role"),
                 "checked": i.get("checked"), "disabled": i.get("disabled")}
                for i in items
                if i.get("role") in ("menuitemradio",) or "council" in str(i.get("text")).lower()
            ],
            "connectors": [
                {"text": str(i.get("text")), "role": i.get("role"),
                 "checked": i.get("checked"), "disabled": i.get("disabled")}
                for i in items if i.get("role") == "menuitemcheckbox"
            ],
            "file_input": self.page.evaluate(dom.FILE_INPUT),
            "computer_button": bool(computer.get("ok")),
            # Prompt-triggered generation cannot be proven without generating (and paying for) an
            # image, so the probe reports whether the build *mentions* images at all; a live
            # generation is what upgrades this to verified (capabilities.py keeps that evidence).
            "image_generation": any(
                "image" in str(item).lower() or "generate" in str(item).lower()
                for item in (i.get("text") for i in items)
            ),
            "tools_menu_items": [str(i.get("text")) for i in items],
        }

    def goto_thread(self, remote_id: str, *, wait_s: float = 15.0) -> dict[str, Any]:
        """Open a specific conversation by its app id — the durable identity, not the tab."""
        if not remote_id:
            raise DriverError("no thread id to open")
        url = threads_mod.thread_url(remote_id)
        self.page.goto(url, wait_until="domcontentloaded", timeout=15000)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            snap = self.snapshot()
            if snap.get("ready") and str(snap.get("thread") or "") == remote_id:
                return {"ok": True, "thread": remote_id, "url": snap.get("url", "")}
            time.sleep(POLL_S)
        raise DriverError(
            f"opened {url} but the app reports thread {self.snapshot().get('thread')!r}",
            "the conversation may have been deleted in the app; "
            "`navig perplexity threads list --all` shows what the registry still holds",
        )

    # ── the app's own history: rows, resume by title, delete ─────────

    def sidebar_rows(self, *, limit: int = 40) -> list[dict[str, Any]]:
        """The conversations the app's sidebar lists (its history, not the registry)."""
        rows = self.page.evaluate(dom.SIDEBAR_ROWS)
        return [{"index": i, "title": r["title"], "active": bool(r["active"])}
                for i, r in enumerate(rows[:limit])]

    # ── media: copy what the window shows out to a file ──────────────

    def screenshot(self, path: str, *, full_page: bool = False) -> dict[str, Any]:
        """Capture the connected window (or the whole page) as a PNG on disk."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=str(target), full_page=full_page, animations="disabled")
        payload = {"ok": target.exists(), "path": str(target)}
        if target.exists():
            payload["bytes"] = target.stat().st_size
        return payload

    def open_route(self, route: str, wait_s: float = 20.0) -> dict[str, Any]:
        """Navigate to one of the app's non-chat surfaces and wait for it to render."""
        base = getattr(self, "base_url", "http://perplexity.localhost")
        self.page.goto(f"{base}{route}", wait_until="domcontentloaded", timeout=int(wait_s * 1000))
        deadline = time.monotonic() + wait_s
        snap: dict[str, Any] = {}
        while time.monotonic() < deadline:
            snap = dict(self.page.evaluate(dom.SURFACE_TEXT))
            # A route "rendered" once its main content is real, not just the sidebar chrome.
            if len(str(snap.get("text") or "")) > 200:
                break
            time.sleep(0.4)
        return snap

    def surface(self, kind: str, wait_s: float = 12.0) -> dict[str, Any]:
        """Read cards off the currently open Computer surface, waiting for a lazy list to render."""
        deadline = time.monotonic() + wait_s
        result: dict[str, Any] = {}
        while time.monotonic() < deadline:
            result = dict(self.page.evaluate(dom.SURFACE_CARDS, kind))
            if result.get("cards"):
                return result
            time.sleep(0.5)
        return result

    def ensure_chat(self) -> None:
        """The chat surfaces need the chat page: Computer pages have no composer or model picker."""
        self.dismiss_onboarding()
        url = str(self.page.url or "")
        if not re.search(r"perplexity\.localhost/(search/|$)", url):
            self.page.goto("http://perplexity.localhost/", wait_until="domcontentloaded")
            time.sleep(0.6)
        # A Computer-mode composer has no model picker: reset the mode so chat/model routing works.
        try:
            if self.mode() != "search":
                self.force_search_mode()
        except Exception:  # noqa: BLE001 - a missing composer is the caller's error to report
            pass

    def dismiss_onboarding(self, rounds: int = 4) -> list[str]:
        """Close the first-run welcome dialog; it dims the page and eats every click."""
        closed: list[str] = []
        for _ in range(rounds):
            try:
                marked = self.page.evaluate(dom.DISMISS_ONBOARDING)
            except Exception:  # noqa: BLE001 - no dialog is the normal case
                break
            if not marked.get("open") or not marked.get("clicked"):
                break
            try:
                self.page.click('[data-navig-dismiss="1"]', force=True)
            except Exception:  # noqa: BLE001
                break
            closed.append(str(marked.get("clicked")))
            time.sleep(0.8)
        return closed

    def force_search_mode(self) -> bool:
        """Select the Search mode through the composer's own mode menu (the chip button)."""
        try:
            chip = self.page.evaluate(dom.MARK_MODE_CHIP)
            if not chip.get("ok"):
                return False
            self.page.click('[data-navig-mode-chip="1"]', force=True)
            time.sleep(0.9)
            marked = self.page.evaluate(dom.MARK_TOOLS_ITEM, "Search")
            if not marked.get("ok"):
                self.page.keyboard.press("Escape")
                return False
            self.page.click('[data-navig-tools-item="1"]', force=True)
            time.sleep(1.2)
            return self.mode() == "search"
        except Exception:  # noqa: BLE001 - the caller reports the page state
            return False

    def search_skills(self, query: str, wait_s: float = 6.0) -> dict[str, Any]:
        """Type into the Skills page's own search box (the catalogue is paginated, not local)."""
        box = self.page.query_selector('input[placeholder="Search skills"]')
        if box is None:
            return {"ok": False, "error": "the skills page has no search box"}
        try:
            box.fill("")
            box.type(query, delay=30)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"could not type in the search box: {exc}"}
        time.sleep(min(wait_s, 4.0))
        return {"ok": True}

    def click_label(self, label: str) -> bool:
        marked = self.page.evaluate(dom.CLICK_LABEL, label)
        if not marked.get("ok"):
            return False
        self.page.click('[data-navig-click="1"]', force=True)
        return True

    def install_skill(self, name: str) -> dict[str, Any]:
        """Click Install on the skill card whose name starts with ``name``, then report what happened."""
        marked = self.page.evaluate(dom.MARK_INSTALL, name)
        if not marked.get("ok"):
            # Install often appears only on hover: move the pointer onto the card first.
            hovered = self.page.evaluate(dom.HOVER_SKILL, name)
            if hovered.get("ok"):
                time.sleep(0.8)
                marked = self.page.evaluate(dom.MARK_INSTALL, name)
        if not marked.get("ok"):
            return {"ok": False, "error": f"no skill card starting with {name!r} has an Install button"}
        self.page.click('[data-navig-install="1"]', force=True)
        time.sleep(2.0)
        page_state = self.page.evaluate(dom.SURFACE_TEXT)
        return {"ok": True, "state": page_state}

    def answer_image_urls(self) -> list[str]:
        """Image URLs the answer embeds (citation favicons and avatars are excluded)."""
        try:
            return [str(url) for url in self.page.evaluate(dom.ANSWER_IMAGES)]
        except Exception:  # noqa: BLE001 - no readable answer is "no images", never an error
            return []

    def first_question(self, wait_s: float = 6.0) -> str:
        """The open conversation's first prompt — the title the app's history shows.

        Waits for the conversation to render: right after a navigation the previous page's
        message list is still in the DOM, and reading it would return the wrong title.
        """
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            try:
                if int(self.snapshot().get("questions") or 0) >= 1:
                    text = clean_text(str(self.page.evaluate(dom.FIRST_QUESTION) or ""))
                    if text:
                        return text
            except Exception:  # noqa: BLE001 - a page mid-navigation is "not yet", not a failure
                pass
            time.sleep(POLL_S)
        return ""

    def find_row(self, title: str) -> dict[str, Any]:
        """Locate the sidebar row for a conversation title. Ambiguity is an error."""
        marked = self.page.evaluate(dom.MARK_SESSION_OPTIONS, title)
        if marked.get("ok"):
            return marked
        if marked.get("candidates"):
            raise DriverError(
                f"{len(marked['candidates'])} conversations start with {title[:40]!r}",
                "candidates: " + " · ".join(marked["candidates"][:5]),
            )
        raise DriverError(
            str(marked.get("error") or "no such conversation in the app's history"),
            "the conversation may have been deleted already; "
            "`navig perplexity threads list --all` shows what the registry still holds",
        )

    def resume_by_title(self, title: str, *, wait_s: float = 15.0) -> dict[str, Any]:
        """Open a conversation from the sidebar by its title — the fallback when its id aged out.

        A stored id can stop resolving (`?error=invalidThread`) while the app still lists the
        conversation. The row is the durable handle; the id is the fast path.
        """
        matched = self.find_row(title)
        hit = self.page.evaluate(dom.MARK_ROW_TITLE)
        if not hit.get("ok"):
            raise DriverError(str(hit.get("error") or "found the row but could not open it"))
        self.page.click('[data-navig-row-title="1"]', force=True)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            snap = self.snapshot()
            if snap.get("ready") and str(snap.get("thread") or ""):
                return {
                    "ok": True,
                    "thread": str(snap["thread"]),
                    "url": snap.get("url", ""),
                    "title": matched.get("title", title),
                }
            time.sleep(POLL_S)
        raise DriverError(f"opened {title!r} but the app shows no conversation")

    def delete_thread(self, title: str, *, expect: str = "", prefer_active: bool = False) -> dict[str, Any]:
        """Delete one conversation from the app: row menu → Delete → confirm → verified gone.

        ``prefer_active`` uses the row the app marks as open — the only precise handle when two
        conversations share a first prompt (open the one you mean by its id first). Only the
        dialog's own Delete button is clicked, after checking the dialog names the same row.
        """
        norm = lambda text: " ".join(str(text or "").split()).strip().lower()  # noqa: E731
        row_title = ""
        if prefer_active:
            active = self.page.evaluate(dom.MARK_ACTIVE_SESSION_OPTIONS)
            if active.get("ok"):
                row_title = str(active.get("title") or "")
        if not row_title:
            matched = self.find_row(title)
            row_title = str(matched.get("title") or title)
        if expect and not self._same_row(row_title, expect):
            raise DriverError(
                f"the matched row reads {row_title!r}, expected {expect!r}",
                "refusing to delete a row whose title does not match the record",
            )
        before = sum(1 for row in self.sidebar_rows() if self._same_row(row["title"], row_title))
        self.page.click('[data-navig-row-options="1"]', force=True)
        deadline = time.monotonic() + 5.0
        item: dict[str, Any] = {}
        while time.monotonic() < deadline:
            item = self.page.evaluate(dom.MARK_SESSION_ITEM, "Delete")
            if item.get("ok"):
                break
            time.sleep(POLL_S)
        if not item.get("ok"):
            raise DriverError(
                "the session menu has no Delete entry",
                str(item.get("labels") or item.get("error") or ""),
            )
        self.page.click('[data-navig-session-item="1"]', force=True)
        deadline = time.monotonic() + 6.0
        dialog: dict[str, Any] = {}
        while time.monotonic() < deadline:
            dialog = self.page.evaluate(dom.DELETE_DIALOG)
            if dialog.get("open"):
                break
            time.sleep(POLL_S)
        if not dialog.get("open"):
            raise DriverError("clicked Delete but no confirmation appeared")
        if not self._same_row(row_title[:40], str(dialog.get("text") or "")[:40]) and \
                norm(row_title)[:40] not in norm(dialog.get("text"))[:200]:
            raise DriverError(
                f"the confirmation names another conversation: {dialog.get('text')!r}",
                "nothing was deleted",
            )
        marked = self.page.evaluate(dom.MARK_DIALOG_ACTION, "Delete")
        if not marked.get("ok"):
            raise DriverError(
                "the confirmation has no Delete button",
                str(dialog.get("buttons")),
            )
        self.page.click('[data-navig-dialog-action="1"]', force=True)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if not self.page.evaluate(dom.DELETE_DIALOG).get("open"):
                break
            time.sleep(POLL_S)
        # Verified by COUNT, not by absence: two conversations may share a first prompt, so the
        # number of matching rows must drop — that is the only honest signal.
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            after = sum(1 for row in self.sidebar_rows() if self._same_row(row["title"], row_title))
            if after < before:
                return {"ok": True, "deleted": True, "title": row_title,
                        "remaining_with_title": after}
            time.sleep(POLL_S)
        raise DriverError(
            f"confirmed the delete but {row_title!r} is still listed",
            "check the app's History before reporting it gone",
        )

    @staticmethod
    def _same_row(left: str, right: str) -> bool:
        """Two sidebar labels name the same conversation (the app lowercases row text)."""
        norm = lambda text: " ".join(str(text or "").split()).strip().lower()  # noqa: E731
        left_n, right_n = norm(left), norm(right)
        if not left_n or not right_n:
            return False
        if left_n == right_n:
            return True
        shorter, longer = sorted((left_n, right_n), key=len)
        return len(shorter) >= 20 and longer.startswith(shorter)

    def verify_target(
        self,
        *,
        model: str | None = None,
        mode: str | None = None,
        thread: str | None = None,
    ) -> dict[str, Any]:
        """Confirm what is actually selected, before a prompt is typed. Never assume."""
        snap = self.snapshot()
        observed = {
            "model": clean_text(snap.get("model") or ""),
            "mode": self.mode(),
            "thread": str(snap.get("thread") or ""),
            "ready": bool(snap.get("ready")),
        }
        if not observed["ready"]:
            raise DriverError("the composer is not on screen", "open a chat in Perplexity")
        if model and clean_text(model).lower() != observed["model"].lower():
            raise DriverError(
                f"model is {observed['model']!r}, expected {model!r}",
                "the model switch did not stick; `navig perplexity models` and retry",
            )
        if mode and mode != "research" and mode != observed["mode"]:
            raise DriverError(
                f"mode is {observed['mode']!r}, expected {mode!r}",
                "the mode switch did not stick",
            )
        if thread and observed["thread"] != thread:
            raise DriverError(
                f"this window is on thread {observed['thread']!r}, not {thread!r}",
                "reopen the thread: `navig perplexity threads resume <alias>`",
            )
        return observed

    def _open_model_menu(self) -> tuple[list[dict[str, Any]], str]:
        """Click the picker open and return its entries (the menu stays open).

        Retries for a few seconds: right after a navigation the composer renders before its
        controls do, and "no model picker" there is a timing artefact, not a missing feature.
        """
        deadline = time.monotonic() + 8.0
        opened: dict[str, Any] = {}
        while time.monotonic() < deadline:
            opened = self.page.evaluate(dom.OPEN_MODEL_MENU)
            if opened.get("ok"):
                break
            time.sleep(POLL_S)
        if not opened.get("ok"):
            raise DriverError(
                opened.get("error") or "no model picker on screen",
                "Open a chat so the composer (and its model picker) is visible.",
            )
        label = str(opened.get("model") or "")
        self.page.click('[data-navig-open="1"]')
        rows: list[dict[str, Any]] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            rows = model_rows(self.page.evaluate(dom.LIST_MODELS))
            if rows:
                break
            time.sleep(POLL_S)
        return rows, label

    def _close_model_menu(self, label: str) -> None:
        try:
            self.page.keyboard.press("Escape")
            self.page.evaluate(
                "() => document.querySelectorAll('[data-navig-open]').forEach("
                "el => el.removeAttribute('data-navig-open'))"
            )
        except Exception:  # noqa: BLE001 - closing a menu must never fail a call
            pass

    def threads(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.page.evaluate(dom.THREADS)
        return [r for r in (rows or [])][:limit]

    # ── actions ──────────────────────────────────────────────────────

    def thinking(self) -> dict[str, Any]:
        """Is the selected model's own Thinking switch available, and is it on?"""
        rows, opened = self._open_model_menu()
        try:
            state = dict(self.page.evaluate(dom.THINKING_STATE))
        finally:
            self._close_model_menu(opened)
        if not rows:
            return {"supported": False, "on": False, "error": "the model menu listed nothing"}
        return state

    def set_thinking(self, on: bool) -> dict[str, Any]:
        """Flip the selected model's Thinking switch and verify the state the app reports."""
        rows, opened = self._open_model_menu()
        try:
            state = dict(self.page.evaluate(dom.THINKING_STATE))
            if not state.get("supported"):
                return {"ok": False, "supported": False,
                        "error": "this build has no Thinking switch in the model menu"}
            if bool(state.get("on")) == bool(on):
                return {"ok": True, "supported": True, "changed": False, "on": bool(on)}
            marked = self.page.evaluate(dom.MARK_THINKING)
            if not marked.get("ok"):
                return {"ok": False, "supported": True, "error": "could not find the Thinking switch"}
            self.page.click('[data-navig-thinking="1"]', force=True)
            time.sleep(0.8)
            after = dict(self.page.evaluate(dom.THINKING_STATE))
            return {"ok": bool(after.get("on")) == bool(on), "supported": True, "changed": True,
                    "on": bool(after.get("on"))}
        finally:
            self._close_model_menu(opened)

    def set_model(self, name: str) -> dict[str, Any]:
        """Switch the composer's model. Refuses a gated tier instead of pretending."""
        rows, opened = self._open_model_menu()
        try:
            target = find_model(rows, name)
            if target is None:
                names = ", ".join(r["label"] for r in rows if not r["gated"]) or "none listed"
                raise DriverError(
                    f"no model named {name!r} (available: {names})",
                    "`navig perplexity models` lists what this account can select.",
                )
            if target["gated"]:
                raise DriverError(
                    f"{target['label']!r} is a gated tier on this account",
                    "Pick a selectable model, or upgrade the plan in the app.",
                )
            marked = self.page.evaluate(dom.MARK_MODEL, target["label"])
            if not marked.get("ok"):
                raise DriverError(f"could not select {target['label']!r}", str(marked.get("error") or ""))
            self.page.click('[data-navig-pick="1"]')
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                snap = self.snapshot()
                if clean_text(snap.get("model") or "").lower() == target["label"].lower():
                    return {"ok": True, "model": target["label"], "previous": opened}
                time.sleep(POLL_S)
            # The composer chip shows a generic label ("Model") for the app's own router, so
            # the menu's checked item is the authoritative witness.
            checked = self._checked_model()
            if checked and checked.lower() == target["label"].lower():
                return {"ok": True, "model": target["label"], "previous": opened, "verified": "menu"}
            raise DriverError(
                f"clicked {target['label']!r} but the picker shows "
                f"{(checked or clean_text(self.snapshot().get('model') or '?'))!r}"
            )
        finally:
            self._close_model_menu(opened)
            try:
                self.page.evaluate(
                    "() => document.querySelectorAll('[data-navig-pick]').forEach("
                    "el => el.removeAttribute('data-navig-pick'))"
                )
            except Exception:  # noqa: BLE001
                pass

    def _checked_model(self) -> str:
        """The model the menu marks as selected — the chip's label is only a display label."""
        rows, opened = self._open_model_menu()
        try:
            return current_model(rows)
        finally:
            self._close_model_menu(opened)

    def new_thread(self) -> dict[str, Any]:
        """Start a fresh conversation (the current one stays in the sidebar)."""
        marked = self.page.evaluate(dom.MARK_NEW_CHAT)
        if marked:
            self.page.click('[data-navig-new="1"]')
        else:
            self.page.goto(dom.NEW_CHAT_URL, wait_until="domcontentloaded", timeout=15000)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snap = self.snapshot()
            if snap.get("ready") and snap.get("answers", 1) == 0 and snap.get("composerChars", 1) == 0:
                return {"ok": True, "thread": snap.get("thread", ""), "via": "button" if marked else "route"}
            time.sleep(POLL_S)
        return {"ok": False, "error": "asked for a new chat but the old conversation is still on screen"}

    def open_thread(self, index: int) -> dict[str, Any]:
        marked = self.page.evaluate(dom.MARK_THREAD, int(index))
        if not marked.get("ok"):
            raise DriverError(
                marked.get("error") or "could not find that conversation",
                f"The sidebar lists {marked.get('count', 0)} recent conversations.",
            )
        self.page.click('[data-navig-thread="1"]')
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self.snapshot().get("ready"):
                return {"ok": True, "title": marked.get("title"), "url": self.page.url}
            time.sleep(POLL_S)
        return {"ok": False, "error": "the conversation did not open", "title": marked.get("title")}

    # ── the point of the package ─────────────────────────────────────

    def ask(
        self,
        question: str,
        *,
        model: str | None = None,
        new: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Type the question, wait for the answer to settle, return it."""
        question = clean_text(question)
        if not question:
            raise DriverError("the question is empty")

        budget = float(timeout or self.timeout)
        started = time.monotonic()

        self.ensure_chat()
        snap = self.snapshot()
        if not snap.get("idle", True):
            # A previous answer is still streaming; appending now would interleave turns.
            if not self._wait_idle(30.0):
                raise DriverError(
                    "the app is still answering the previous question",
                    "Wait for it to finish, or open a new chat: `navig perplexity new`.",
                )
        if new:
            result = self.new_thread()
            if not result.get("ok"):
                raise DriverError(result.get("error") or "could not start a new chat")

        if model:
            self.set_model(model)

        before = self.snapshot()
        wrote = self._write(question)
        self._submit()
        if not self._await_turn_start(before, wait_s=10.0):
            # One retry: a click can land while the window is still settling after a route
            # change. Sending twice would create two turns, so this only re-submits the
            # text that is still sitting in the composer.
            if self.snapshot().get("composerChars", 0) > 0:
                self._submit()
            if not self._await_turn_start(before, wait_s=10.0):
                raise DriverError(
                    "the question never started a turn",
                    "Perplexity ignored the submit — look at the app window: a permission "
                    "prompt or a modal blocks the composer.",
                )

        deadline = started + budget
        answer_chars: Any = -1
        stable_since = 0.0
        saw_answer = False
        while time.monotonic() < deadline:
            snap = self.snapshot()
            new_images = int(snap.get("pageImages", 0)) - int(before.get("pageImages", 0))
            if snap.get("answers", 0) > before.get("answers", 0) or new_images > 0:
                saw_answer = True
                chars = int(snap.get("answerChars", 0))
                signature = (chars, int(snap.get("pageImages", 0)))
                if signature != answer_chars:
                    answer_chars = signature
                    stable_since = time.monotonic()
                settled = (time.monotonic() - stable_since) >= self.settle
                if settled and snap.get("idle", False):
                    return self._finish(question, snap, started, complete=True,
                                        cleared=int(wrote.get("cleared") or 0))
            time.sleep(POLL_S)

        snap = self.snapshot()
        if int(snap.get("pageImages", 0)) > int(before.get("pageImages", 0)):
            return self._finish(question, snap, started, complete=True,
                                cleared=int(wrote.get("cleared") or 0))
        if saw_answer:
            return self._finish(question, snap, started, complete=False,
                                cleared=int(wrote.get("cleared") or 0))
        raise DriverError(
            f"no answer appeared within {budget:.0f}s",
            "Perplexity may be asking a clarifying question, or the turn never submitted — "
            "look at the app window.",
        )

    def _write(self, question: str) -> dict[str, Any]:
        """Put the text in the composer without firing Enter mid-prompt.

        ``insert_text`` is one input event, so a multi-line prompt cannot be submitted
        halfway through and a long paste does not cost one keystroke round-trip each.

        A draft the operator left behind is cleared, not appended to — and the returned
        ``cleared`` count is what makes that visible instead of silent.
        """
        page = self.page
        page.click(dom.ASK_INPUT)
        cleared = int(self.snapshot().get("composerChars", 0))
        if cleared:
            try:
                page.keyboard.press(select_all_key())
                page.keyboard.press("Backspace")
            except Exception:  # noqa: BLE001 - an empty composer has nothing to select
                pass
        page.keyboard.insert_text(question)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self.snapshot().get("composerChars", 0) > 0:
                return {"cleared": cleared}
            time.sleep(POLL_S)
        raise DriverError(
            "the composer stayed empty after typing",
            "Focus may be in another window; click the Perplexity composer and retry.",
        )

    def _submit(self) -> None:
        button = self.page.query_selector(dom.SUBMIT)
        if button is not None:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    if not button.is_disabled():
                        break
                except Exception:  # noqa: BLE001
                    break
                time.sleep(0.1)
            button.click()
            return
        # No Submit button (an older build, or a mode without one): Enter sends.
        self.page.keyboard.press("Enter")

    def _await_turn_start(self, before: dict[str, Any], wait_s: float = 10.0) -> bool:
        """Did the submit actually start a turn? Streaming or a new message block counts."""
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            snap = self.snapshot()
            if snap.get("streaming"):
                return True
            if snap.get("answers", 0) > before.get("answers", 0):
                return True
            if snap.get("questions", 0) > before.get("questions", 0):
                return True
            time.sleep(POLL_S)
        return False

    def _wait_idle(self, wait_s: float) -> bool:
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if self.snapshot().get("idle", True):
                return True
            time.sleep(POLL_S)
        return False

    def _finish(
        self,
        question: str,
        snap: dict[str, Any],
        started: float,
        *,
        complete: bool,
        cleared: int = 0,
        warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        raw = self.page.evaluate(dom.EXTRACT_ANSWER) or {}
        payload = answer_payload(
            question=question,
            answer=raw.get("text") or "",
            sources=raw.get("sources") or [],
            model=clean_text(snap.get("model") or ""),
            thread=str(snap.get("thread") or ""),
            elapsed=time.monotonic() - started,
        )
        images = [str(url) for url in
                  (snap.get("pageImageUrls") or snap.get("answerImageUrls") or [])]
        if images:
            payload["images"] = images
            payload["ok"] = bool(payload.get("ok")) or bool(images)
        notes = list(warnings or [])
        if cleared:
            notes.append(
                f"cleared a {cleared}-character draft that was in the composer before asking"
            )
        if is_mojibake(str(raw.get("text") or "")):
            notes.append(
                "the app rendered some characters as replacement glyphs — expect garbled "
                "text if the answer is in a non-Latin script"
            )
        if not complete:
            notes.append("the answer was still changing when the timeout hit — treat it as partial")
            payload["partial"] = True
        if notes:
            payload["warnings"] = notes
        return payload
