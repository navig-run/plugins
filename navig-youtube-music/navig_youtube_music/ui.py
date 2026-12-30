"""DOM readers for the surfaces the native API does not expose.

The native API covers playback, queue, likes and navigation-by-id. **Search, library,
playlist pages and history exist only in the app's rendered YouTube Music UI**, so they are
read over the CDP transport — the same app window the operator sees, driven through the app's
own ``yt-navigate`` router (the mechanism its native API uses internally). Nothing here calls
YouTube's internal endpoints, copies cookies or mints tokens.

Two hard-won rules are encoded here (both measured against the live 1.8.4-rc.0 build):

* **YouTube Music is an SPA that keeps previous pages mounted.** A naive
  ``document.querySelectorAll`` saw 241 row elements for a page that showed 14 — the rest were
  a hidden previous route. Every reader therefore scopes to the *active route container*
  (``#content > ytmusic-browse-response`` or ``#content > ytmusic-search-page``), never the
  whole document.
* **The route changes before its data renders.** Reading the moment the URL updates returned
  the previous page's rows (an album query answered with history rows). Readers wait for the
  route's own shell and for two identical row samples before extracting.

Every reader is a pure ``parse_*`` function (unit-testable with captured fixtures) plus a thin
live wrapper that waits for the page to settle before reading.
"""

from __future__ import annotations

import re
import time
from typing import Any, Iterable

from . import cdp
from .errors import NO_MATCH, TIMEOUT, MusicError
from .models import HistoryEntry, SearchCandidate, normalize_text

#: Every list row on search/library/playlist/artist/history pages uses these components.
_LIST_SELECTOR = (
    "ytmusic-responsive-list-item-renderer, "
    "ytmusic-two-row-item-renderer"
)

#: The active page container: the SPA mounts a hidden old route beside the live one.
_JS_ACTIVE_ROOT = """(() => {
  const content = document.querySelector('ytmusic-app-layout #content')
    || document.querySelector('#content');
  if (!content) return document;
  const candidates = Array.from(content.children).filter((el) => {
    if (el.hasAttribute('hidden')) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  });
  const page = candidates.find((el) =>
    el.tagName === 'YTMUSIC-BROWSE-RESPONSE' || el.tagName === 'YTMUSIC-SEARCH-PAGE');
  return page || candidates[0] || content;
})()"""

#: One JS reader for all list surfaces. Keep selectors here, not in the orchestration.
READ_ROWS_JS = """(() => {
  const root = ACTIVEROOT;
  const els = Array.from(root.querySelectorAll("SELECTOR")).filter(
    (el) => !el.closest('[hidden]')
  );
  const rows = els.map((el, index) => {
    const d = el.data || {};
    const nav = d.navigationEndpoint || {};
    const watch = nav.watchEndpoint || {};
    const browse = nav.browseEndpoint || {};
    const watchPlaylist = nav.watchPlaylistEndpoint || {};
    const cols = (d.flexColumns || []).map((c) => {
      const text = ((c.musicResponsiveListItemFlexColumnRenderer || {}).text) || {};
      return ((text.runs || []).map((r) => r.text || '')).join('');
    });
    const titleEl = el.querySelector('.title, yt-formatted-string.title');
    const anchor = el.querySelector('a[href]');
    const fixed = Array.from(el.querySelectorAll('.fixed-columns yt-formatted-string'))
      .map((n) => (n.textContent || '').trim()).filter(Boolean);
    const href = anchor ? anchor.getAttribute('href') : null;
    const hrefVideo = href && /[?&]v=([A-Za-z0-9_-]{11})/.exec(href);
    const hrefList = href && /[?&]list=([A-Za-z0-9_-]+)/.exec(href);
    const subtitleEl = el.querySelector(
      '.secondary-flex-columns, ytmusic-two-row-item-renderer .subtitle, .subtitle'
    );
    return {
      index,
      title: titleEl
        ? (titleEl.getAttribute('title') || (titleEl.textContent || '').trim())
        : (cols[0] || ''),
      columns: cols,
      subtitle_text: subtitleEl ? (subtitleEl.textContent || '').trim().replace(/\\s+/g, ' ') : '',
      fixed,
      href,
      videoId: watch.videoId || (hrefVideo ? hrefVideo[1] : null),
      browseId: browse.browseId || null,
      pageType: (((((browse.browseEndpointContextSupportedConfigs || {})
        .browseEndpointContextMusicConfig) || {}).pageType) || null),
      playlistId: watchPlaylist.playlistId || (hrefList ? hrefList[1] : null)
    };
  }).filter((row) => row.title);
  return {url: location.href, title: document.title, count: rows.length, rows};
})()""".replace("SELECTOR", _LIST_SELECTOR).replace("ACTIVEROOT", _JS_ACTIVE_ROOT)

#: History groups its rows under relative date shelves ("Today", "This week", …).
READ_HISTORY_JS = """(() => {
  const root = ACTIVEROOT;
  const groups = [];
  let current = '';
  const nodes = Array.from(root.querySelectorAll(
    'ytmusic-shelf-renderer, ytmusic-item-section-renderer, ytmusic-responsive-list-item-renderer'
  )).filter((el) => !el.closest('[hidden]'));
  const rows = [];
  for (const node of nodes) {
    if (node.tagName === 'YTMUSIC-SHELF-RENDERER' || node.tagName === 'YTMUSIC-ITEM-SECTION-RENDERER') {
      const heading = node.querySelector('ytmusic-shelf-header-renderer, #title, .title');
      const text = heading ? (heading.textContent || '').trim() : '';
      if (text && text.length <= 40) current = text;
      continue;
    }
    const d = node.data || {};
    const nav = d.navigationEndpoint || {};
    const watch = nav.watchEndpoint || {};
    const cols = (d.flexColumns || []).map((c) => {
      const text = ((c.musicResponsiveListItemFlexColumnRenderer || {}).text) || {};
      return ((text.runs || []).map((r) => r.text || '')).join('');
    });
    const titleEl = node.querySelector('.title');
    const anchor = node.querySelector('a[href]');
    const href = anchor ? anchor.getAttribute('href') : null;
    const hrefVideo = href && /[?&]v=([A-Za-z0-9_-]{11})/.exec(href);
    rows.push({
      title: titleEl ? (titleEl.getAttribute('title') || titleEl.textContent.trim()) : (cols[0] || ''),
      columns: cols,
      href,
      videoId: watch.videoId || (hrefVideo ? hrefVideo[1] : null),
      group: current,
    });
  }
  return {url: location.href, title: document.title, rows};
})()""".replace("ACTIVEROOT", _JS_ACTIVE_ROOT)

#: Header/title of a detail page (album/playlist/artist).
READ_PAGE_HEADER_JS = """(() => {
  const root = ACTIVEROOT;
  const scope = root && root.querySelectorAll ? root : document;
  const header = scope.querySelector(
    'ytmusic-detail-header-renderer, ytmusic-responsive-header-renderer, ' +
    'ytmusic-immersive-header-renderer, ytmusic-header-renderer'
  ) || document.querySelector('ytmusic-detail-header-renderer, ytmusic-responsive-header-renderer');
  let headerTitle = '';
  let subtitle = '';
  if (header) {
    const titleEl = header.querySelector('#title, .title, yt-formatted-string.title');
    headerTitle = titleEl
      ? (titleEl.textContent || '').trim()
      : ((header.innerText || '').split('\\n').map((s) => s.trim()).filter(Boolean)[0] || '');
    const subtitleEl = header.querySelector('.subtitle, .description, #subtitle');
    subtitle = subtitleEl
      ? (subtitleEl.textContent || '').trim().replace(/\\s+/g, ' ')
      : ((header.innerText || '').split('\\n').map((s) => s.trim()).filter(Boolean)[1] || '');
  }
  return {
    url: location.href,
    title: (document.title || '').replace(/\\s*-\\s*YouTube Music\\s*$/, '').trim(),
    header_title: headerTitle,
    subtitle: subtitle
  };
})()""".replace("ACTIVEROOT", _JS_ACTIVE_ROOT)

#: Player-bar truth the native API does not report: exact repeat mode and shuffle.
READ_PLAYER_FLAGS_JS = """(() => {
  const bar = document.querySelector('ytmusic-player-bar');
  const player = document.querySelector('#movie_player');
  let playerState = null;
  try { playerState = player && player.getPlayerState ? player.getPlayerState() : null; } catch (e) {}
  return {
    repeat: ((bar && bar.getAttribute('repeat-mode')) || '').toUpperCase(),
    shuffle: !!(bar && bar.hasAttribute('shuffle-on')),
    player_state: playerState,
    url: location.href
  };
})()"""

#: Click the artist page's own header play control (absent in this build; callers fall back).
CLICK_ARTIST_PLAY_JS = """(() => {
  const root = ACTIVEROOT;
  const header = root.querySelector('ytmusic-immersive-header-renderer, ytmusic-detail-header-renderer')
    || document.querySelector('ytmusic-immersive-header-renderer');
  if (!header) return {ok: false, reason: 'no artist header'};
  const button = header.querySelector(
    'ytmusic-play-button-renderer, button[aria-label="Play"], [aria-label="Play"]'
  );
  if (!button) return {ok: false, reason: 'no header play button'};
  button.click();
  return {ok: true, control: button.getAttribute('aria-label') || button.tagName};
})()""".replace("ACTIVEROOT", _JS_ACTIVE_ROOT)

#: Extract the canonical playlist id from an album page URL.
READ_LOCATION_JS = "(() => ({href: location.href, title: document.title}))()"
READ_LOCATION_LIST_JS = """(() => {
  try { return new URL(location.href).searchParams.get('list') || ''; }
  catch (e) { return ''; }
})()"""

#: Row signature used to wait for a route to finish rendering (two identical samples).
_ROWS_SIGNATURE_JS = """(() => {
  const root = ACTIVEROOT;
  return Array.from(root.querySelectorAll("SELECTOR"))
    .filter((el) => !el.closest('[hidden]'))
    .slice(0, 6)
    .map((el) => {
      const t = el.querySelector('.title');
      return (t ? (t.getAttribute('title') || t.textContent || '') : '').trim().slice(0, 60);
    })
    .join('\\u0001');
})()""".replace("SELECTOR", _LIST_SELECTOR).replace("ACTIVEROOT", _JS_ACTIVE_ROOT)

#: The search page is only "ready" once the route AND its own shell are rendered.
_SEARCH_READY_JS = """(() => {
  const href = location.href;
  const query = (() => { try { return new URL(href).searchParams.get('q') || ''; } catch (e) { return ''; } })();
  const page = document.querySelector('#content > ytmusic-search-page:not([hidden]), ytmusic-search-page:not([hidden])');
  const chips = document.querySelectorAll('ytmusic-search-page ytmusic-chip-cloud-chip-renderer').length;
  return {ready: href.indexOf('/search') !== -1 && !!query && !!page && chips > 0, href, query};
})()"""

_ROWS_READY_JS = """(() => {
  const root = ACTIVEROOT;
  const el = root.querySelector("SELECTOR");
  return !!el && !el.closest('[hidden]');
})()""".replace("SELECTOR", _LIST_SELECTOR).replace("ACTIVEROOT", _JS_ACTIVE_ROOT)


def _strip_display_marks(text: str) -> str:
    """Drop bidi/zero-width marks YouTube Music emits in some titles (``\\u200e``)."""
    cleaned = (text or "").replace("\u200e", "").replace("\u200f", "")
    for mark in ("\u202a", "\u202b", "\u202c", "\u2066", "\u2067", "\u2068", "\u2069"):
        cleaned = cleaned.replace(mark, "")
    return " ".join(cleaned.split())


# ── pure parsing ────────────────────────────────────────────────────────────


def classify_row(row: dict[str, Any]) -> str:
    """Type a row from its ids, never from its display text."""
    page_type = str(row.get("pageType") or "")
    if page_type.endswith("MUSIC_PAGE_TYPE_ALBUM"):
        return "album"
    if page_type.endswith("MUSIC_PAGE_TYPE_ARTIST"):
        return "artist"
    if page_type.endswith("MUSIC_PAGE_TYPE_PLAYLIST"):
        return "playlist"
    browse_id = str(row.get("browseId") or "")
    if browse_id.startswith("MPREb_"):
        return "album"
    if browse_id.startswith("UC"):
        return "artist"
    if browse_id.startswith("VLP") or str(row.get("href") or "").startswith("playlist?list="):
        return "playlist"
    if row.get("videoId"):
        return "song"
    href = str(row.get("href") or "")
    if href.startswith("watch") and re.search(r"[?&]v=[A-Za-z0-9_-]{11}", href):
        return "song"
    return "unknown"


def playlist_id_from_row(row: dict[str, Any]) -> str:
    """Normalize the app's ``VLP…`` browse id / ``playlist?list=VLPL…`` href to a raw id."""
    playlist_id = str(row.get("playlistId") or "").strip()
    if playlist_id:
        return playlist_id
    browse_id = str(row.get("browseId") or "").strip()
    if browse_id.startswith("VLP"):
        return browse_id[2:]
    href = str(row.get("href") or "")
    match = re.search(r"[?&]list=([A-Za-z0-9_-]+)", href)
    if match:
        candidate = match.group(1)
        return candidate[2:] if candidate.startswith("VL") else candidate
    return ""


def parse_rows(
    payload: dict[str, Any] | None,
    *,
    kind: str | None = None,
    provenance: str = "cdp:ui",
) -> list[SearchCandidate]:
    """Turn one rendered list into typed candidates; optionally keep one kind only."""
    rows = (payload or {}).get("rows") or []
    candidates: list[SearchCandidate] = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        if str(raw.get("href") or "").startswith("watch?playlist="):
            continue  # a "Shuffle all"-style shortcut, not a track
        row_kind = classify_row(raw)
        if kind and row_kind != kind:
            continue
        title = _strip_display_marks(str(raw.get("title") or ""))
        if not title:
            continue  # a zero-width-only row is not a result
        columns = [str(part).strip() for part in (raw.get("columns") or []) if str(part).strip()]
        subtitle = " · ".join(columns[1:]) if len(columns) > 1 else ""
        if not subtitle:
            subtitle = _strip_display_marks(str(raw.get("subtitle_text") or ""))
        fixed = [str(part).strip() for part in (raw.get("fixed") or []) if str(part).strip()]
        candidates.append(
            SearchCandidate(
                title=title,
                kind=row_kind,
                video_id=str(raw.get("videoId") or "").strip(),
                browse_id=str(raw.get("browseId") or "").strip(),
                playlist_id=playlist_id_from_row(raw),
                page_type=str(raw.get("pageType") or ""),
                subtitle=subtitle,
                duration=fixed[0] if fixed else "",
                href=str(raw.get("href") or ""),
                index=int(raw.get("index") or 0),
                provenance=provenance,
            )
        )
    return candidates


def parse_history(payload: dict[str, Any] | None) -> list[HistoryEntry]:
    rows = (payload or {}).get("rows") or []
    entries: list[HistoryEntry] = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        title = _strip_display_marks(str(raw.get("title") or ""))
        if not title:
            continue
        columns = [str(part).strip() for part in (raw.get("columns") or []) if str(part).strip()]
        video_id = str(raw.get("videoId") or "").strip()
        if not video_id:
            match = re.search(r"[?&]v=([A-Za-z0-9_-]{11})", str(raw.get("href") or ""))
            video_id = match.group(1) if match else ""
        entries.append(
            HistoryEntry(
                title=title,
                video_id=video_id,
                artists=_strip_display_marks(columns[1]) if len(columns) > 1 else "",
                time_group=_strip_display_marks(str(raw.get("group") or "")),
                position=len(entries),
            )
        )
    return entries


def parse_candidates(
    candidates: Iterable[SearchCandidate], query: str
) -> list[SearchCandidate]:
    """Order search candidates for a query: exact title, then prefix, then contains.

    Deterministic and stable. The caller decides whether the winner is unambiguous; this
    function never drops a near-miss silently (the ambiguity error lists them).
    """
    needle = normalize_text(query)
    artist_part, _, title_part = needle.partition(" ")

    def score(candidate: SearchCandidate) -> tuple[int, int, int]:
        title = normalize_text(candidate.title)
        subtitle = normalize_text(candidate.subtitle)
        if not needle:
            return (0, 0, -candidate.index)
        if title == needle:
            rank = 100
        elif title.startswith(needle):
            rank = 80
        elif needle in title:
            rank = 60
        elif title in needle:
            rank = 40
        else:
            rank = 0
        tokens = [token for token in needle.split() if len(token) > 2]
        matched = sum(1 for token in tokens if token in title or token in subtitle)
        if title_part and artist_part:
            rank += min(20, matched * 5)
        elif matched:
            rank += min(10, matched * 2)
        return (rank, matched, -candidate.index)

    return sorted(candidates, key=score, reverse=True)


# ── live readers (thin wrappers over CDPSession) ────────────────────────────


#: The real track list on a playlist page (recommendation shelves reuse the same row
#: renderer; measured 36 rows on a 2-track playlist).
SHELF_VIDEO_IDS_JS = (
    "(() => Array.from(document.querySelectorAll("
    "'ytmusic-playlist-shelf-renderer ytmusic-responsive-list-item-renderer'))"
    ".map((row) => ((row.data || {}).videoId || '')).filter(Boolean))()"
)


def _read_rows(session: cdp.CDPSession, *, timeout: float = 15.0) -> dict[str, Any]:
    payload = session.wait_for_js(
        f"(() => {{ const p = {READ_ROWS_JS}; return p.count ? p : null; }})()",
        timeout=timeout,
    )
    return payload if isinstance(payload, dict) else {"rows": []}


def _navigate(session: cdp.CDPSession, endpoint: dict[str, Any], *, wait_js: str, timeout: float) -> None:
    session.dispatch_navigation(endpoint)
    session.wait_for_js(wait_js, timeout=timeout)


def _url_contains(fragment: str) -> str:
    return f"(() => location.href.indexOf({fragment!r}) !== -1)()"


def _wait_rows_stable(session: cdp.CDPSession, *, timeout: float = 8.0) -> None:
    """Wait until the active route's list stops changing (two identical samples)."""
    deadline = time.monotonic() + max(1.0, timeout)
    previous = None
    while time.monotonic() < deadline:
        signature = session.evaluate(_ROWS_SIGNATURE_JS)
        if signature and signature == previous:
            return
        previous = signature
        time.sleep(0.3)
    # Not fatal: the caller's parse reports whatever the app ended up showing.


def _wait_active_rows(session: cdp.CDPSession, *, timeout: float = 15.0) -> None:
    """Wait for the active route's rows to render; an empty page is a valid outcome."""
    try:
        session.wait_for_js(_ROWS_READY_JS, timeout=timeout)
    except MusicError as exc:
        if exc.code == TIMEOUT:
            return  # the route is loaded but shows no rows (empty playlist/search)
        raise
    _wait_rows_stable(session)


def search(session: cdp.CDPSession, query: str, *, kind: str | None = None) -> list[SearchCandidate]:
    """Search the app's own UI and return typed candidates (all kinds, or one)."""
    import json as _json

    text = (query or "").strip()
    if not text:
        raise MusicError("INVALID_INPUT", "a search query is required")
    session.dispatch_navigation({"searchEndpoint": {"query": text}})
    wanted = _json.dumps(text)
    session.wait_for_js(
        f"(() => {{ const s = {_SEARCH_READY_JS}; return s.ready && s.query === {wanted}; }})()",
        timeout=20.0,
    )
    _wait_active_rows(session)
    candidates = parse_rows(_read_rows(session), kind=kind, provenance="cdp:search")
    if not candidates:
        _wait_active_rows(session, timeout=6.0)
        candidates = parse_rows(_read_rows(session), kind=kind, provenance="cdp:search")
    return candidates


def library_playlists(session: cdp.CDPSession) -> list[SearchCandidate]:
    _navigate(
        session,
        {"browseEndpoint": {"browseId": "FEmusic_liked_playlists"}},
        wait_js=_url_contains("/library/playlists"),
        timeout=15.0,
    )
    _wait_active_rows(session)
    candidates = parse_rows(_read_rows(session), provenance="cdp:library")
    # The library route mixes "New playlist" and the Liked Music auto-playlist with user
    # playlists; keep only rows that carry a playlist id.
    return [candidate for candidate in candidates if candidate.playlist_id]


def library_songs(session: cdp.CDPSession) -> list[SearchCandidate]:
    _navigate(
        session,
        {"browseEndpoint": {"browseId": "FEmusic_liked_videos"}},
        wait_js=_url_contains("/library/songs"),
        timeout=15.0,
    )
    _wait_active_rows(session)
    rows = parse_rows(_read_rows(session), kind="song", provenance="cdp:library")
    return [candidate for candidate in rows if candidate.video_id]


def history(session: cdp.CDPSession) -> list[HistoryEntry]:
    _navigate(
        session,
        {"browseEndpoint": {"browseId": "FEmusic_history"}},
        wait_js=_url_contains("/history"),
        timeout=15.0,
    )
    session.wait_for_js(
        f"(() => {{ const p = {READ_HISTORY_JS}; return p.rows.length ? p : null; }})()",
        timeout=15.0,
    )
    _wait_rows_stable(session)
    payload = session.wait_for_js(
        f"(() => {{ const p = {READ_HISTORY_JS}; return p.rows.length ? p : null; }})()",
        timeout=10.0,
    )
    return parse_history(payload)


def playlist_page(session: cdp.CDPSession, playlist_id: str, *, timeout: float = 15.0) -> dict[str, Any]:
    """Open a playlist/album page and read its header + tracks."""
    playlist_id = (playlist_id or "").strip()
    if not playlist_id:
        raise MusicError("INVALID_INPUT", "a playlist id is required")
    _navigate(
        session,
        {"browseEndpoint": {"browseId": "VL" + playlist_id}},
        wait_js=_url_contains(f"list={playlist_id}"),
        timeout=timeout,
    )
    _wait_active_rows(session, timeout=timeout)
    header = session.evaluate(READ_PAGE_HEADER_JS) or {}
    rows = _read_rows(session, timeout=timeout)
    tracks = parse_rows(rows, provenance="cdp:playlist")
    shelf_ids = set(session.evaluate(SHELF_VIDEO_IDS_JS) or [])
    if shelf_ids:
        tracks = [track for track in tracks if track.video_id in shelf_ids]
    return {
        "playlist_id": playlist_id,
        "url": header.get("url", ""),
        "title": header.get("header_title") or header.get("title") or "",
        "tracks": [candidate.as_dict() for candidate in tracks if candidate.video_id],
    }


def resolve_album_playlist_id(
    session: cdp.CDPSession, browse_id: str, *, timeout: float = 15.0
) -> dict[str, Any]:
    """Open an album page and read the canonical ``OLAK…`` playlist id it resolves to."""
    browse_id = (browse_id or "").strip()
    if not browse_id:
        raise MusicError("INVALID_INPUT", "an album browse id is required")
    _navigate(
        session,
        {"browseEndpoint": {"browseId": browse_id}},
        wait_js=_url_contains("/playlist?list="),
        timeout=timeout,
    )
    _wait_active_rows(session, timeout=timeout)
    playlist_id = str(session.evaluate(READ_LOCATION_LIST_JS) or "").strip()
    header = session.evaluate(READ_PAGE_HEADER_JS) or {}
    if not playlist_id:
        raise MusicError(
            NO_MATCH,
            "the album page did not expose a playlist id",
            "The app's album route changed; retry or play a track from search results instead.",
            {"browse_id": browse_id, "page": header},
        )
    return {
        "browse_id": browse_id,
        "playlist_id": playlist_id,
        "title": header.get("header_title") or header.get("title") or "",
        "subtitle": header.get("subtitle", ""),
    }


def artist_page(
    session: cdp.CDPSession,
    *,
    browse_id: str = "",
    handle: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Open an artist page and read its header + top songs."""
    if not browse_id and not handle:
        raise MusicError("INVALID_INPUT", "an artist browse id or handle is required")
    if browse_id:
        endpoint: dict[str, Any] = {"browseEndpoint": {"browseId": browse_id}}
        wait = "(() => /\\/channel\\/|\\/@/.test(location.href))()"
    else:
        endpoint = {"urlEndpoint": {"url": f"https://music.youtube.com/@{handle.lstrip('@')}"}}
        wait = _url_contains("@" + handle.lstrip("@"))
    _navigate(session, endpoint, wait_js=wait, timeout=timeout)
    _wait_active_rows(session, timeout=timeout)
    header = session.evaluate(READ_PAGE_HEADER_JS) or {}
    rows = _read_rows(session, timeout=timeout)
    return {
        "url": header.get("url", ""),
        "title": header.get("header_title") or header.get("title") or handle or browse_id,
        "top_songs": [
            candidate.as_dict()
            for candidate in parse_rows(rows, kind="song", provenance="cdp:artist")
            if candidate.video_id
        ],
    }


def click_artist_play(session: cdp.CDPSession) -> dict[str, Any]:
    result = session.evaluate(CLICK_ARTIST_PLAY_JS) or {}
    if not result.get("ok"):
        raise MusicError(
            NO_MATCH,
            f"the artist page has no play control ({result.get('reason', 'unknown')})",
            "Fall back to playing the artist's top song (deterministic policy).",
            {"reason": result.get("reason", "")},
        )
    return {"ok": True, "control": result.get("control", "artist-header-play")}


def player_flags(session: cdp.CDPSession) -> dict[str, Any]:
    payload = session.evaluate(READ_PLAYER_FLAGS_JS) or {}
    return {
        "repeat": str(payload.get("repeat") or "").upper(),
        "shuffle": bool(payload.get("shuffle")),
        "player_state": payload.get("player_state"),
        "url": payload.get("url", ""),
    }
