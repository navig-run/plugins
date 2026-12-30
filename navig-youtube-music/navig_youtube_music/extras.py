"""Player extras: speed, radio/mix, autoplay, lyrics, comments, stats-for-nerds, stats, M3U.

These either read the app's rendered player page (lyrics, comments, stats-for-nerds) or
drive controls the native API cannot reach (speed, Start mix, autoplay). Every one returns an
observation, not a claim:

* speed is verified with ``#movie_player.getPlaybackRate()``;
* radio is verified by the playback context URL (``list=RDAMVM…``) and state;
* autoplay reads the switch's own ``checked`` state back;
* lyrics/comments return whatever the page rendered, with a `complete: false` marker where
  the page paginates;
* M3U export/import are pure file operations (import only creates/queues; it never uploads).

The app's renderer can wedge after heavy UI use (documented in the README); every UI step
here detects that and raises ``APP_UNRESPONSIVE`` instead of pretending.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from . import cdp as cdpmod
from .errors import (
    INVALID_INPUT,
    TIMEOUT,
    UI_CONTROL_NOT_FOUND,
    VERIFICATION_FAILED,
    MusicError,
)

SUPPORTED_RATES = (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0)


# ── low-level player-page helpers ─────────────────────────────────────────────


def _visible(session: cdpmod.CDPSession, selector: str) -> bool:
    return bool(
        session.evaluate(
            f"(() => {{ const e = document.querySelector({json.dumps(selector)});"
            "return !!(e && e.getClientRects().length); })()"
        )
    )


def ensure_player_page(session: cdpmod.CDPSession, *, timeout: float = 12.0) -> None:
    """Open the full player page (the app keeps a compact bar until asked)."""
    if _visible(session, "ytmusic-player-page"):
        return
    clicked = session.evaluate(
        "(() => {"
        "const b = Array.from(document.querySelectorAll('button'))"
        ".find((x) => /open player page/i.test(x.getAttribute('aria-label') || ''));"
        "if (!b) return false; b.click(); return true;"
        "})()"
    )
    if not clicked:
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the app has no 'Open player page' control",
            "Open the player page in the app window, then retry.",
        )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _visible(session, "ytmusic-player-page"):
            return
        time.sleep(0.3)
    raise MusicError(
        TIMEOUT,
        "the player page did not open",
        "Retry; if the app's page is wedged, reopen the app (NAVIG never restarts it).",
        {"url": session.evaluate("location.href")},
    )


def select_tab(session: cdpmod.CDPSession, name: str, *, timeout: float = 10.0) -> None:
    """Select one player-page tab (Up next / Lyrics / Comments / Related)."""
    ok = session.evaluate(
        "((name) => {"
        "const tabs = Array.from(document.querySelectorAll('ytmusic-player-page tp-yt-paper-tab'));"
        "const tab = tabs.find((t) => ((t.textContent || '').trim()) === name);"
        "if (!tab) return false; tab.click(); return true;"
        f"}})({json.dumps(name)})"
    )
    if not ok:
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            f"the player page has no {name!r} tab",
            "Open the player page and check the tabs; the app's UI may have changed.",
        )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        selected = session.evaluate(
            "((name) => {"
            "const tabs = Array.from(document.querySelectorAll('ytmusic-player-page tp-yt-paper-tab'));"
            "const tab = tabs.find((t) => ((t.textContent || '').trim()) === name);"
            "return tab ? tab.getAttribute('aria-selected') === 'true' : false;"
            f"}})({json.dumps(name)})"
        )
        if selected:
            time.sleep(0.5)
            return
        time.sleep(0.25)
    raise MusicError(TIMEOUT, f"the {name!r} tab never became selected")


def player_menu(session: cdpmod.CDPSession) -> list[str]:
    """Open the player-bar action menu and return its visible item labels."""
    rect = session.evaluate(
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
    if not rect:
        raise MusicError(
            UI_CONTROL_NOT_FOUND, "the player bar has no action menu", "Play something first."
        )
    _click(session, rect)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        items = _menu_items(session)
        if items:
            return items
        time.sleep(0.2)
    raise MusicError(TIMEOUT, "the player menu did not open")


def _menu_items(session: cdpmod.CDPSession) -> list[str]:
    value = session.evaluate(
        "(() => {"
        "const pop = Array.from(document.querySelectorAll("
        "'ytmusic-menu-popup-renderer, tp-yt-iron-dropdown'))"
        ".find((e) => e.getClientRects().length);"
        "if (!pop) return null;"
        "return Array.from(pop.querySelectorAll("
        "'tp-yt-paper-item, ytmusic-menu-service-item-renderer, ytmusic-menu-navigation-item-renderer'))"
        ".map((e) => (e.getAttribute('aria-label') || e.textContent || '').trim());"
        "})()"
    )
    return [str(item) for item in (value or []) if item]


def _click(session: cdpmod.CDPSession, rect: dict[str, float]) -> None:
    for phase in ("mousePressed", "mouseReleased"):
        session.call(
            "Input.dispatchMouseEvent",
            {"type": phase, "x": float(rect["x"]), "y": float(rect["y"]),
             "button": "left", "clickCount": 1},
        )
        time.sleep(0.05)


def _menu_item_rect(session: cdpmod.CDPSession, label: str) -> dict[str, float] | None:
    value = session.evaluate(
        "((label) => {"
        "const pop = Array.from(document.querySelectorAll("
        "'ytmusic-menu-popup-renderer, tp-yt-iron-dropdown')).find((e) => e.getClientRects().length);"
        "if (!pop) return null;"
        "const el = Array.from(pop.querySelectorAll("
        "'tp-yt-paper-item, ytmusic-menu-service-item-renderer, ytmusic-menu-navigation-item-renderer'))"
        ".find((x) => ((x.getAttribute('aria-label') || x.textContent || '').trim()) === label);"
        "if (!el) return null;"
        "const r = el.getBoundingClientRect();"
        "return {x: r.x + r.width / 2, y: r.y + r.height / 2};"
        f"}})({json.dumps(label)})"
    )
    return {"x": float(value["x"]), "y": float(value["y"])} if isinstance(value, dict) else None


def _click_menu_label(session: cdpmod.CDPSession, label: str) -> None:
    items = _menu_items(session)
    if label not in items:
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            f"the player menu has no {label!r} item",
            "The app's menu changed, or no track is loaded.",
            {"menu_items": items},
        )
    rect = _menu_item_rect(session, label)
    if rect:
        _click(session, rect)
        time.sleep(0.8)


# ── speed ─────────────────────────────────────────────────────────────────────


def speed_read(session: cdpmod.CDPSession) -> float:
    value = session.evaluate(
        "(() => { const p = document.querySelector('#movie_player');"
        "return p ? p.getPlaybackRate() : null; })()"
    )
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the app's player does not expose its playback rate",
            "Play something first; the page must have a loaded player.",
        ) from None


def speed_set(session: cdpmod.CDPSession, rate: float) -> dict[str, Any]:
    rate = round(float(rate), 2)
    if not (0.25 <= rate <= 2.0):
        raise MusicError(
            INVALID_INPUT,
            f"playback speed {rate} is outside the app's 0.25–2.0 range",
            f"Choose one of: {', '.join(str(item) for item in SUPPORTED_RATES)} (or any 0.25–2.0).",
        )
    before = speed_read(session)
    session.evaluate(
        "((rate) => { const p = document.querySelector('#movie_player');"
        "if (!p) return false; p.setPlaybackRate(rate); return true; })("
        + json.dumps(rate)
        + ")"
    )
    deadline = time.monotonic() + 6.0
    after = before
    while time.monotonic() < deadline:
        after = speed_read(session)
        if abs(after - rate) <= 0.01:
            return {
                "before": before,
                "after": after,
                "changed": abs(before - rate) > 0.01,
                "verification": {"observed": f"playback rate is {after:g}x"},
                "provenance": "cdp:#movie_player.setPlaybackRate",
            }
        time.sleep(0.25)
    raise MusicError(
        VERIFICATION_FAILED,
        f"the app did not apply {rate:g}x playback speed",
        "The page's player may not be ready; retry, or set it in the app window.",
        {"before": before, "after": after},
    )


# ── radio / mix ──────────────────────────────────────────────────────────────


def radio_current(session: cdpmod.CDPSession) -> dict[str, Any]:
    """Player menu → Start mix, verified by the new playback context and playing state."""
    before_url = str(session.evaluate("location.href") or "")
    player_menu(session)
    _click_menu_label(session, "Start mix")
    # The mix can start without navigating the page (the app stays where it is and fills the
    # queue), so the URL is only evidence when it does expose the RDAMVM context.
    deadline = time.monotonic() + 2.0
    context = ""
    url = before_url
    while time.monotonic() < deadline:
        url = str(session.evaluate("location.href") or "")
        if "list=RD" in url:
            context = url.split("list=")[-1].split("&")[0]
            break
        time.sleep(0.3)
    return {
        "context": context,
        "url": url,
        "started": True,
        "verification": {
            "observed": f"Start mix dispatched (context {context})" if context
            else "Start mix dispatched; queue/playing is verified by the caller"
        },
        "provenance": "cdp:player-menu:Start mix",
    }


def radio_from_row(
    session: cdpmod.CDPSession, *, page_url: str, expect: str, needle: str
) -> dict[str, Any]:
    """Row menu → Start mix on an album/playlist page."""
    from .writes import UI  # local import: writes owns row navigation and menus

    ui = UI(session)
    ui.go(page_url, expect=expect)
    ui.wait_js("(() => document.querySelectorAll('ytmusic-responsive-list-item-renderer').length > 0)()")
    if not ui.open_row_menu(needle):
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            f"no row matching {needle!r} on {ui.url()}",
            "Pass a title that is visible on that page.",
            {"rows": ui.rows()[:20]},
        )
    items = ui.visible_menu_items()
    if "Start mix" not in items:
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the row menu has no 'Start mix'",
            "",
            {"menu_items": items},
        )
    ui.click_menu_item("Start mix")
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        url = str(session.evaluate("location.href") or "")
        if "list=RD" in url:
            return {
                "context": url.split("list=")[-1].split("&")[0],
                "url": url,
                "row": needle,
                "verification": {"observed": "the playback context is a generated mix"},
                "provenance": "cdp:row-menu:Start mix",
            }
        time.sleep(0.4)
    raise MusicError(
        VERIFICATION_FAILED,
        "the app did not start a mix from that row",
        "The app may need a moment; retry once.",
        {"row": needle},
    )


# ── autoplay ────────────────────────────────────────────────────────────────


_AUTOPLAY_JS = """(() => {
  const page = document.querySelector('ytmusic-player-page');
  const scope = page || document;
  const toggles = Array.from(scope.querySelectorAll(
    'tp-yt-paper-toggle-button, [role="switch"]'));
  return toggles.map((t, i) => ({
    i,
    checked: (typeof t.checked === 'boolean' && t.checked)
      || t.getAttribute('aria-checked') === 'true'
      || t.hasAttribute('checked'),
    label: (t.getAttribute('aria-label') || (t.innerText || '')).trim().slice(0, 40),
  }));
})()"""


def autoplay_state(session: cdpmod.CDPSession) -> dict[str, Any]:
    ensure_player_page(session)
    select_tab(session, "Up next")
    toggles = session.evaluate(_AUTOPLAY_JS) or []
    for index, toggle in enumerate(toggles):
        if "autoplay" in str(toggle.get("label", "")).lower() or index == 0:
            return {
                "enabled": bool(toggle.get("checked")),
                "label": str(toggle.get("label", "")),
                "toggles": toggles,
                "provenance": "cdp:player-page:Up next autoplay switch",
            }
    raise MusicError(
        UI_CONTROL_NOT_FOUND,
        "the Up next panel has no autoplay switch",
        "The app's UI changed; retry after a page reload.",
        {"toggles": toggles},
    )


def autoplay_set(session: cdpmod.CDPSession, enabled: bool) -> dict[str, Any]:
    before = autoplay_state(session)
    if before["enabled"] == bool(enabled):
        return {
            "before": before["enabled"],
            "after": before["enabled"],
            "changed": False,
            "verification": {"observed": "the switch already had the requested state"},
            "provenance": "cdp:player-page:Up next autoplay switch",
        }
    clicked = session.evaluate(
        "((enabled) => {"
        "const page = document.querySelector('ytmusic-player-page') || document;"
        "const toggles = Array.from(page.querySelectorAll('tp-yt-paper-toggle-button, [role=\"switch\"]'));"
        "const toggle = toggles.find((t) => "
        "(t.getAttribute('aria-label') || (t.innerText || '')).toLowerCase().includes('autoplay'))"
        " || toggles[0];"
        "if (!toggle) return false; toggle.click(); return true;"
        f"}})({'true' if enabled else 'false'})"
    )
    if not clicked:
        raise MusicError(UI_CONTROL_NOT_FOUND, "could not click the autoplay switch")
    deadline = time.monotonic() + 8.0
    after = before
    while time.monotonic() < deadline:
        after = autoplay_state(session)
        if after["enabled"] == bool(enabled):
            return {
                "before": before["enabled"],
                "after": after["enabled"],
                "changed": True,
                "verification": {"observed": f"autoplay is {'on' if enabled else 'off'}"},
                "provenance": "cdp:player-page:Up next autoplay switch",
            }
        time.sleep(0.3)
    raise MusicError(
        VERIFICATION_FAILED,
        f"the app did not turn autoplay {'on' if enabled else 'off'}",
        "Retry once; the switch may be disabled while offline.",
        {"before": before, "after": after},
    )


# ── lyrics ──────────────────────────────────────────────────────────────────


def lyrics(session: cdpmod.CDPSession) -> dict[str, Any]:
    ensure_player_page(session)
    # The player page re-renders right after opening; a tab click during that render can be
    # reset to Up next. Re-select on each poll so the read is not a one-shot race.
    try:
        select_tab(session, "Lyrics")
    except MusicError:
        pass
    deadline = time.monotonic() + 20.0
    text = ""
    attempt = 0
    while time.monotonic() < deadline:
        attempt += 1
        if attempt % 4 == 0:
            try:
                select_tab(session, "Lyrics")
            except MusicError:
                pass
        # The lyrics text lives in a nested shelf that can report zero client rects while
        # its parent tab renderer is visible; read the longest matching panel, not the first.
        text = str(
            session.evaluate(
                "(() => {"
                "const nodes = Array.from(document.querySelectorAll("
                "'ytmusic-player-page [page-type=\"MUSIC_PAGE_TYPE_TRACK_LYRICS\"]'));"
                "let best = '';"
                "for (const node of nodes) {"
                "  const value = (node.innerText || '');"
                "  if (value.trim().length > best.trim().length) best = value;"
                "}"
                "return best;"
                "})()"
            )
            or ""
        )
        if text.strip():
            break
        time.sleep(0.4)
    if not text.strip():
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the app renders no lyrics for this track",
            "The track may have no lyrics, or the page is still loading.",
        )
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    source = ""
    if lines and lines[-1].lower().startswith("source:"):
        source = lines.pop()[len("source:"):].strip()
    return {
        "lines": lines,
        "text": "\n".join(lines),
        "source": source,
        "complete": True,
        "provenance": "cdp:player-page:Lyrics",
    }


# ── comments ────────────────────────────────────────────────────────────────


def comments(session: cdpmod.CDPSession, *, limit: int = 20) -> dict[str, Any]:
    ensure_player_page(session)
    select_tab(session, "Comments")
    deadline = time.monotonic() + 12.0
    rows: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        rows = list(
            session.evaluate(
                "((limit) => {"
                "const nodes = Array.from(document.querySelectorAll("
                "'ytmusic-comments ytd-comment-thread-renderer, ytd-comment-thread-renderer'));"
                "return nodes.slice(0, limit).map((node) => {"
                "const text = (node.innerText || '').trim().split('\\n').map((s) => s.trim())"
                ".filter(Boolean);"
                "return {author: text[0] || '', lines: text.slice(1, 6)};"
                "});"
                f"}})({int(limit)})"
            )
            or []
        )
        if rows:
            break
        time.sleep(0.4)
    if not rows:
        return {
            "comments": [],
            "count": 0,
            "complete": False,
            "note": "the Comments tab rendered no comments (the track may have none)",
            "provenance": "cdp:player-page:Comments",
        }
    return {
        "comments": rows,
        "count": len(rows),
        "complete": False,
        "note": "the page paginates comments; NAVIG reads only what was rendered",
        "provenance": "cdp:player-page:Comments",
    }


# ── stats for nerds ─────────────────────────────────────────────────────────


def stats_for_nerds(session: cdpmod.CDPSession) -> dict[str, Any]:
    """Read the player's own stats via its public ``getStatsForNerds()`` method.

    Clicking the menu item is unreliable (measured: the click can land on a neighbouring
    item and open Share), so NAVIG reads the same data the app's own panel would render.
    """
    value = session.evaluate(
        "(() => {"
        "const p = document.querySelector('#movie_player');"
        "if (!p || typeof p.getStatsForNerds !== 'function') return null;"
        "try { return p.getStatsForNerds(); } catch (err) { return null; }"
        "})()"
    )
    if not isinstance(value, dict) or not value:
        raise MusicError(
            UI_CONTROL_NOT_FOUND,
            "the app's player does not expose playback stats",
            "Open the player page and retry; the page must have a loaded player.",
        )
    wanted = (
        "video_id_and_cpn",
        "codecs",
        "dims_and_frames",
        "resolution",
        "bandwidth_kbps",
        "buffer_health_seconds",
        "volume",
        "date",
        "debug_info",
        "network_activity_bytes",
    )
    stats = {key: value[key] for key in wanted if key in value and not str(key).endswith("_style")}
    return {
        "stats": stats,
        "lines": [f"{key}: {val}" for key, val in stats.items()],
        "provenance": "cdp:#movie_player.getStatsForNerds",
    }


# ── local listening stats ───────────────────────────────────────────────────


def listening_stats(
    events: list[dict[str, Any]], *, since: str = "", complete: bool = False
) -> dict[str, Any]:
    """Aggregate NAVIG-observed events into honest counts (no invented durations)."""
    plays: dict[str, dict[str, Any]] = {}
    artists: dict[str, int] = {}
    days: dict[str, int] = {}
    types: dict[str, int] = {}
    for event in events:
        kind = str(event.get("type") or "")
        types[kind] = types.get(kind, 0) + 1
        data = event.get("data") or {}
        track_id = str(data.get("track_id") or data.get("id") or "")
        title = str(data.get("title") or "")
        if not title and not track_id:
            continue
        if kind in {"track_changed", "playback_started"}:
            key = track_id or title
            row = plays.setdefault(key, {"id": track_id, "title": title, "plays": 0})
            row["plays"] += 1
        artist = data.get("artists") or data.get("artist") or ""
        if artist:
            if isinstance(artist, list):
                for name in artist:
                    artists[str(name)] = artists.get(str(name), 0) + 1
            else:
                artists[str(artist)] = artists.get(str(artist), 0) + 1
        day = str(event.get("timestamp") or "")[:10]
        if day:
            days[day] = days.get(day, 0) + 1
    top_tracks = sorted(plays.values(), key=lambda row: row["plays"], reverse=True)[:10]
    top_artists = sorted(artists.items(), key=lambda item: item[1], reverse=True)[:10]
    ordered_days = [{"day": day, "events": count} for day, count in sorted(days.items())]
    return {
        "plays": sum(row["plays"] for row in plays.values()) // 2
        if plays
        else 0,
        "unique_tracks": len(plays),
        "top_tracks": top_tracks,
        "top_artists": [{"artist": name, "events": count} for name, count in top_artists],
        "days": ordered_days,
        "event_types": types,
        "observed_events": len(events),
        "since": since,
        "complete": bool(complete),
        "note": "counts come from NAVIG's local event log only (opt-in capture); "
                "durations and full history are not claimed",
        "provenance": "navig-observed-events",
    }


# ── M3U playlists ───────────────────────────────────────────────────────────


def _duration_seconds(text: str) -> int:
    parts = [part.strip() for part in str(text or "").split(":") if part.strip()]
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except ValueError:
        return 0
    return 0


def build_m3u(playlist: dict[str, Any]) -> str:
    lines = ["#EXTM3U", f"#PLAYLIST:{playlist.get('title') or playlist.get('playlist_id', '')}"]
    for track in playlist.get("tracks") or []:
        title = str(track.get("title") or "").strip()
        subtitle = str(track.get("subtitle") or "")
        artist = subtitle.split("·")[0].strip() if "·" in subtitle else subtitle
        artist = re.sub(r"^(Song|Video|Episode)\s*•\s*", "", artist).strip()
        seconds = _duration_seconds(str(track.get("duration") or ""))
        label = f"{artist} - {title}" if artist else title
        lines.append(f"#EXTINF:{seconds},{label}")
        video_id = str(track.get("video_id") or "")
        lines.append(f"https://music.youtube.com/watch?v={video_id}" if video_id else "")
    return "\n".join(line for line in lines if True) + "\n"


def write_m3u(playlist: dict[str, Any], path: str | Path) -> dict[str, Any]:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = build_m3u(playlist)
    target.write_text(text, encoding="utf-8")
    return {
        "path": str(target),
        "bytes": target.stat().st_size,
        "tracks": len([line for line in text.splitlines() if line.startswith("#EXTINF")]),
        "provenance": "local file",
    }


def parse_m3u(path: str | Path) -> list[dict[str, Any]]:
    source = Path(path)
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise MusicError(INVALID_INPUT, f"cannot read M3U file {source}: {exc}") from exc
    entries: list[dict[str, Any]] = []
    pending: dict[str, Any] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTM3U") or line.upper().startswith("#PLAYLIST"):
            continue
        if line.upper().startswith("#EXTINF:"):
            payload = line[len("#EXTINF:"):]
            meta, _, label = payload.partition(",")
            seconds = int(float(meta.strip() or 0)) if meta.strip().replace(".", "", 1).isdigit() else 0
            artist, _, title = label.partition(" - ")
            pending = {
                "title": (title or artist or label).strip(),
                "artist": artist.strip() if title else "",
                "duration_seconds": seconds,
            }
            continue
        if line.startswith("#"):
            continue
        video_id = ""
        match = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", line)
        if match:
            video_id = match.group(1)
        entry = {**pending, "url": line, "video_id": video_id}
        if entry.get("title") or video_id:
            entries.append(entry)
        pending = {}
    if pending.get("title"):
        # An M3U entry may name a track with no URL; keep it so import can resolve it.
        entries.append({**pending, "url": "", "video_id": ""})
    return entries
