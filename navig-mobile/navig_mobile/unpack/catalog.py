"""Per-game internet catalog: screenshots, latest-version research, the OUTDATED list.

Three deterministic layers, one contract:

* **Screenshots** — Steam store first (search → appdetails → first screenshot, else the
  header image), Wikidata P18 → Commons FilePath as the web fallback, then a recorded
  miss. Bytes are validated by magic number before they ever touch a game folder
  (``_games/<Game>/screenshot.*`` — the gallery picks them up for free).
* **Versions** — the local version is parsed from the archive names; the latest version
  comes from a drop-in research JSON (agent pass, highest confidence), else an optional
  in-command keyless ``web_search`` probe (medium), else it stays unknown. Precedence is
  always research > probe > local-only, and confidence is always recorded.
* **Outputs** — ``_catalog/catalog.json`` (atomic), ``_catalog/research/`` (drop-ins),
  ``_catalog/cache/`` (resolution + search caches), and the master ``OUTDATED.md`` with
  the damaged-source re-download rows the owner asked for.

Every network call goes through ``navig_sdk.ssrf.safe_get`` and every function takes an
injectable ``get_json``/``get_bytes`` seam, so the test suite never touches the network.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

from navig_mobile.unpack import pc

Log = Callable[[str], None]

STEAM_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) navig-games"
RESOLVE_TTL = 14 * 86400
SEARCH_TTL = 7 * 86400
BAD_NAME = ("soundtrack", "original soundtrack", "demo", "dlc", " ost", "-ost", "artwork")
IMAGE_EXTS = (".jpg", ".png", ".webp", ".gif")


# ── HTTP seam (SSRF-guarded, injectable) ─────────────────────────────────────

_WD_LOCK = None  # created lazily so importing the module stays dependency-free
_WD_NEXT = [0.0]


def _throttle(url: str) -> None:
    """Wikidata/Wikimedia politeness: serialize + 0.5 s spacing (429s otherwise)."""
    if "wikidata.org" not in url and "wikimedia.org" not in url:
        return
    global _WD_LOCK
    import threading

    if _WD_LOCK is None:
        _WD_LOCK = threading.Lock()
    with _WD_LOCK:
        wait = _WD_NEXT[0] - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _WD_NEXT[0] = time.monotonic() + 0.5


def _default_get(url: str, *, params: Optional[dict] = None, timeout: int = 20) -> bytes:
    from navig_sdk.ssrf import policy_from_config, safe_get

    last: Optional[Exception] = None
    for attempt in range(3):
        _throttle(url)
        try:
            resp = safe_get(url, policy_from_config(), params=params, timeout=timeout,
                            headers={"User-Agent": STEAM_UA})
            if resp.status_code == 429 and attempt < 2:
                time.sleep(8.0 * (attempt + 1))  # rate-limit windows are long, not 2 s
                continue
            if resp.status_code in (500, 502, 503, 504) and attempt < 2:
                time.sleep(2 ** attempt * 2.0)
                continue
            resp.raise_for_status()
            return resp.content
        except Exception as exc:  # noqa: BLE001 — network layer; callers decide what survives
            last = exc
            if attempt < 2:
                time.sleep(2 ** attempt * 2.0)
    raise last if last else RuntimeError("fetch failed")


def _default_get_json(url: str, *, params: Optional[dict] = None, timeout: int = 20) -> dict:
    return json.loads(_default_get(url, params=params, timeout=timeout).decode("utf-8",
                                                                              errors="replace"))


def _image_ext(data: bytes) -> Optional[str]:
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:4] == b"GIF8":
        return ".gif"
    return None


def _norm(name: str) -> str:
    return re.sub(r"[^0-9a-z]+", "", name.lower())


_VERSION_TOKEN = re.compile(r"(?i)^v?\d+(\.\d+)+$|^v?\d+$")


def search_variants(name: str) -> list[str]:
    """Candidate search queries for a messy manifest name, best first.

    ``RimWorld.Royalty v1.1.2552`` finds nothing anywhere; ``RimWorld Royalty`` finds
    the store page instantly. Rule: original → version tokens dropped, dotted words
    split → first two words.
    """
    out: list[str] = []

    def add(s: str) -> None:
        s = re.sub(r"\s+", " ", s.replace("_", " ")).strip(" .-")
        if s and s.lower() not in {v.lower() for v in out}:
            out.append(s)

    add(name)
    kept: list[str] = []
    for tok in re.split(r"[\s_]+", name.strip()):
        if not tok:
            continue
        if _VERSION_TOKEN.match(tok) or re.fullmatch(r"\(\d{4,6}\)", tok):
            continue  # version units are noise — but later words (gog, edition) are not
        for piece in re.split(r"\.+", tok):
            piece = piece.strip(".")
            if piece and not _VERSION_TOKEN.match(piece):
                kept.append(piece)
    add(" ".join(kept))
    if len(kept) >= 2 and len(kept[0]) >= 4:
        add(" ".join(kept[:2]))
    return out


# ── Steam (first source) ─────────────────────────────────────────────────────

def steam_search(name: str, *, get_json: Callable = _default_get_json) -> Optional[dict]:
    """Name → best appid across search variants. Exact > either-direction substring > first."""
    for query in search_variants(name):
        hit = _steam_search_query(query, get_json=get_json)
        if hit:
            return hit
    return None


def _steam_search_query(query: str, *, get_json: Callable) -> Optional[dict]:
    try:
        data = get_json("https://store.steampowered.com/search/results/",
                        params={"term": query, "json": 1, "l": "english", "cc": "US"})
    except Exception:  # noqa: BLE001 — a failed source is a miss, never an abort
        return None
    items = data.get("items") or []
    if not items:
        return None
    q = _norm(query)

    def good(item: dict) -> bool:
        low = (item.get("name") or "").lower()
        return not any(b in low for b in BAD_NAME)

    exact = [i for i in items if _norm(i.get("name", "")) == q and good(i)]
    # either-direction containment: "rimworld" must match the query "RimWorld Royalty"
    sub = [i for i in items
           if good(i) and q and (q in _norm(i.get("name", ""))
                                 or (len(_norm(i.get("name", ""))) >= 6
                                     and _norm(i.get("name", "")) in q))]
    any_good = [i for i in items if good(i)]
    pick = (exact or sub or any_good or items)[0]
    m = re.search(r"/apps/(\d+)/", pick.get("logo", "") or "")
    if not m:
        return None
    return {"appid": m.group(1), "search_name": pick.get("name", "")}


def steam_details(appid: str, *, get_json: Callable = _default_get_json) -> dict:
    try:
        data = get_json("https://store.steampowered.com/api/appdetails",
                        params={"appids": appid, "cc": "us"})
    except Exception:  # noqa: BLE001
        return {}
    entry = data.get(str(appid)) or {}
    return entry.get("data", {}) if entry.get("success") else {}


def steam_screenshot_url(name: str, *, get_json: Callable = _default_get_json
                         ) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """(image url, appid, store page url) — first screenshot, else the header image."""
    hit = steam_search(name, get_json=get_json)
    if not hit:
        return None, None, None
    details = steam_details(hit["appid"], get_json=get_json)
    shots = details.get("screenshots") or []
    url = None
    if shots and shots[0].get("path_full"):
        url = shots[0]["path_full"]
    elif details.get("header_image"):
        url = details["header_image"]
    store = f"https://store.steampowered.com/app/{hit['appid']}/"
    return url, hit["appid"], store


# ── Wikidata (web fallback) ──────────────────────────────────────────────────

def wikidata_image_url(name: str, *, get_json: Callable = _default_get_json) -> Optional[str]:
    """Wikidata P18 → Commons file URL.

    Lessons from the first live passes: scan EVERY hit for a P18 (the first item often
    has none), search EN *and* RU (Russian-titled games find nothing in EN), prefer hits
    whose description says it is a game ('Gorky' otherwise lands on the writer's square),
    and search messy manifest names through ``search_variants`` — the raw
    ``RimWorld.Royalty v1.1.2552`` finds nothing anywhere.
    """
    for query in search_variants(name):
        url = _wikidata_image_query(query, get_json=get_json)
        if url:
            return url
    return None


def _wikidata_image_query(name: str, *, get_json: Callable) -> Optional[str]:
    try:
        hits: list[dict] = []
        # EN for everything; RU only when the name actually carries Cyrillic
        # (each extra search costs a rate-limited request).
        languages = ("en", "ru") if re.search(r"[Ѐ-ӿ]", name) else ("en",)
        for lang in languages:
            search = get_json("https://www.wikidata.org/w/api.php",
                              params={"action": "wbsearchentities", "search": name,
                                      "language": lang, "format": "json", "limit": 5})
            hits = search.get("search") or []
            if hits:
                break
        if not hits:
            return None

        def is_game(h: dict) -> bool:
            d = (h.get("description") or "").lower()
            return "game" in d or "игр" in d

        ordered = sorted(hits, key=lambda h: not is_game(h))  # game hits first
        ids = "|".join(h["id"] for h in ordered[:5])
        ent = get_json("https://www.wikidata.org/w/api.php",
                       params={"action": "wbgetentities", "ids": ids,
                               "props": "claims", "format": "json"})
        entities = ent.get("entities") or {}
        for hit in ordered:
            claims = (entities.get(hit["id"]) or {}).get("claims") or {}
            p18 = claims.get("P18") or []
            if not p18:
                continue
            value = p18[0].get("mainsnak", {}).get("datavalue", {}).get("value")
            filename = value if isinstance(value, str) else (value or {}).get("id")
            if not filename:
                continue
            return ("https://commons.wikimedia.org/wiki/Special:FilePath/"
                    + quote(filename.replace(" ", "_")) + "?width=1024")
        return None
    except Exception:  # noqa: BLE001 — fallback source: a miss is fine
        return None


# ── screenshot fetch ─────────────────────────────────────────────────────────

def fetch_screenshot(game_dir: Path, name: str, *, force: bool = False,
                     get_json: Optional[Callable] = None,
                     get_bytes: Optional[Callable] = None) -> dict:
    """Write ``screenshot.<ext>`` into ``game_dir`` (Steam → Wikidata → recorded miss).

    ``get_json``/``get_bytes`` resolve at call time (module globals) so tests can
    monkeypatch the seam without the command plumbing injections through.
    """
    get_json = get_json or _default_get_json
    get_bytes = get_bytes or _default_get
    record: dict = {"screenshot": None, "source": None, "url": None, "appid": None,
                    "store_url": None}
    for ext in IMAGE_EXTS:
        existing = game_dir / f"screenshot{ext}"
        if existing.exists() and not force:
            record.update({"screenshot": existing.name, "source": "existing"})
            return record

    candidates: list[tuple[str, dict]] = []
    url, appid, store = steam_screenshot_url(name, get_json=get_json)
    if url:
        candidates.append(("steam", {"url": url, "appid": appid, "store_url": store}))
    wd = wikidata_image_url(name, get_json=get_json)
    if wd:
        candidates.append(("wikidata", {"url": wd}))

    for source, meta in candidates:
        try:
            data = get_bytes(meta["url"])
        except Exception:  # noqa: BLE001 — one dead CDN must not kill the chain
            continue
        ext = _image_ext(data)
        if not ext:  # an HTML error page, not an image
            continue
        dest = game_dir / f"screenshot{ext}"
        dest.write_bytes(data)
        record.update({"screenshot": dest.name, "source": source, **meta})
        return record
    return record


# ── version parsing / comparing ──────────────────────────────────────────────

def parse_local_version(name: str, parts: list[str]) -> tuple[str, str]:
    """(version, kind) from the archive names — ``("unknown", "unknown")`` when unclear."""
    # underscores are word characters: "…_II_1.09_…" must give the digit a \b boundary
    text = " ".join([*(parts or []), name or ""]).replace("_", " ")
    m = re.search(r"(?i)(?:^|[\s_])(\d{4})\s+v(\d+(?:\.\d+)+)", text)
    if m:
        return m.group(2), "named-year"
    m = re.search(r"(?i)\bv?(\d+(?:\.\d+){1,3})\b", text)
    if m:
        return m.group(1), "semver"
    m = re.search(r"(?i)\bv(\d+)[\s._](\d+)\b", text)
    if m:
        return f"{m.group(1)}.{m.group(2)}", "semver"
    m = re.search(r"\((\d{4,6})\)", text)
    if m:
        return f"build {m.group(1)}", "build"
    return "unknown", "unknown"


def version_lt(a: str, b: str) -> Optional[bool]:
    """a < b, or None when either side is not comparable (never a wrong verdict)."""
    if not a or not b or a == "unknown" or b == "unknown" or a.startswith("build ") \
            or b.startswith("build "):
        return None
    try:
        from packaging.version import InvalidVersion, Version

        try:
            return Version(a) < Version(b)
        except InvalidVersion:
            return None
    except ImportError:
        def tup(s: str) -> tuple:
            return tuple(int(x) for x in re.findall(r"\d+", s))
        return tup(a) < tup(b)


# ── research / probe ─────────────────────────────────────────────────────────

def _research_path(root: Path, name: str) -> Path:
    return root / "_catalog" / "research" / f"{pc.safe_name(name)}.json"


def load_research(root: Path, name: str) -> Optional[dict]:
    path = _research_path(root, name)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def probe_latest(name: str, root: Path, *, refresh: bool = False,
                 search: Optional[Callable] = None) -> Optional[dict]:
    """Keyless in-command search probe (medium confidence, 7-day cache)."""
    cache = root / "_catalog" / "cache" / "search" / f"{pc.safe_name(name)}.json"
    if cache.exists() and not refresh:
        try:
            saved = json.loads(cache.read_text(encoding="utf-8"))
            if time.time() - saved.get("at", 0) < SEARCH_TTL:
                return saved.get("result")
        except (OSError, ValueError):
            pass
    if search is None:
        try:
            from navig.tools.web import web_search
        except Exception:  # noqa: BLE001 — probe is best-effort by contract
            return None

        def search(q: str):
            return web_search(q, count=5)

    try:
        res = search(f'"{name}" game latest version')
        items = getattr(res, "results", None) or []
        if not items:
            return None
        first = items[0]
        blob = f"{getattr(first, 'title', '')} {getattr(first, 'snippet', '')}"
        m = re.search(r"(?i)\b(?:v|version\s+)?(\d+(?:\.\d+){1,3})\b", blob)
        result = {"latest_version": m.group(1) if m else None,
                  "source_url": getattr(first, "url", ""),
                  "confidence": "medium" if m else "unknown"}
    except Exception:  # noqa: BLE001
        return None
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"at": time.time(), "result": result}, indent=1),
                     encoding="utf-8")
    return result


# ── catalog + OUTDATED.md ────────────────────────────────────────────────────

def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _screenshot_of(game_dir: Path) -> Optional[str]:
    for ext in IMAGE_EXTS:
        if (game_dir / f"screenshot{ext}").exists():
            return f"screenshot{ext}"
    return None


def build_catalog(root: Path, *, probe: bool = False, refresh: bool = False,
                  search: Optional[Callable] = None,
                  log: Log = print) -> dict:
    """Merge manifest + research + probe into ``_catalog/catalog.json`` + ``OUTDATED.md``."""
    manifest = pc.load_manifest(root)
    games: dict[str, dict] = {}
    for name, rec in sorted(manifest.get("games", {}).items()):
        if rec.get("status") not in ("done", "failed"):
            continue  # duplicates/skipped/needs-install never enter the list
        game_dir = root / pc.GAMES_DIR / pc.safe_name(name)
        local, kind = parse_local_version(name, rec.get("parts") or [])
        research = load_research(root, name)
        source = None
        latest = None
        confidence = "unknown"
        if research and research.get("latest_version"):
            latest = str(research["latest_version"])
            source = research.get("source_url")
            confidence = research.get("confidence", "high")
        elif probe:
            p = probe_latest(name, root, refresh=refresh, search=search)
            if p and p.get("latest_version"):
                latest = str(p["latest_version"])
                source = p.get("source_url")
                confidence = p.get("confidence", "medium")
        outdated = None
        if latest and kind in ("semver", "named-year"):
            outdated = version_lt(local, latest)
        games[name] = {
            "name": name,
            "status": rec.get("status"),
            "local_version": local,
            "local_version_kind": kind,
            "latest_version": latest,
            "latest_source": source,
            "confidence": confidence,
            "screenshot": _screenshot_of(game_dir),
            "outdated": outdated,
            "research": str(_research_path(root, name).relative_to(root)) if research else None,
            "updated_at": time.strftime("%Y-%m-%d %H:%M"),
        }
    payload = {"generated": time.strftime("%Y-%m-%d %H:%M:%S"), "games": games}
    _atomic_write(root / "_catalog" / "catalog.json",
                  json.dumps(payload, indent=1, ensure_ascii=False))
    summary = _write_outdated(root, games)
    summary["games"] = len(games)
    log("catalog: " + " · ".join(f"{k}={v}" for k, v in summary.items()))
    return summary


def _row(game: dict) -> str:
    source = game.get("latest_source") or ""
    link = f"[source]({source})" if source else "—"
    query = f'"{game["name"]}" latest version download'
    return (f"| {game['name']} | {game['local_version']} | {game.get('latest_version') or '—'} "
            f"| {game['confidence']} | {link} | `{query}` |")


def _write_outdated(root: Path, games: dict[str, dict]) -> dict:
    header = ["# OUTDATED — games worth re-downloading", "",
              f"Generated {time.strftime('%Y-%m-%d %H:%M')} by `navig unpack versions`.",
              "The owner downloads newer builds; nothing is fetched or executed here.", ""]
    damaged = [g for g in games.values() if g["status"] == "failed"]
    rows = list(games.values())
    outdated = [g for g in rows if g["outdated"] is True]
    manual = [g for g in rows if g["status"] == "done"
              and (g["outdated"] is None or g["local_version_kind"] in ("unknown", "build"))]

    lines = list(header)
    lines += ["## Re-download (damaged sources)", "",
              "| Game | Local file | Problem | Suggested search |", "|---|---|---|---|"]
    if damaged:
        manifest = pc.load_manifest(root)
        for g in damaged:
            parts = ", ".join(manifest["games"].get(g["name"], {}).get("parts") or ["?"])
            problem = (manifest["games"].get(g["name"], {}).get("error") or "source damaged")[:120]
            query = f'"{g["name"]}" latest version download'
            lines.append(f"| {g['name']} | {parts} | {problem} | `{query}` |")
    else:
        lines.append("| — | — | — | — |")

    lines += ["", "## Outdated (latest > local)", "",
              "| Game | Local | Latest | Confidence | Source | Suggested download query |",
              "|---|---|---|---|---|---|"]
    lines += [_row(g) for g in sorted(outdated, key=lambda g: g["name"])] or ["| — | — | — | — | — | — |"]

    lines += ["", "## Needs manual check (local version unknown, build-id only, or no research)", "",
              "| Game | Local | Latest | Confidence | Source | Suggested download query |",
              "|---|---|---|---|---|---|"]
    lines += [_row(g) for g in sorted(manual, key=lambda g: g["name"])] or ["| — | — | — | — | — | — |"]
    lines.append("")
    _atomic_write(root / "OUTDATED.md", "\n".join(lines))
    return {"outdated": len(outdated), "damaged": len(damaged), "manual": len(manual)}


# ── batch screenshot pass ────────────────────────────────────────────────────

def fetch_all_screenshots(root: Path, *, only: Optional[str] = None, force: bool = False,
                          max_workers: int = 4,
                          get_json: Optional[Callable] = None,
                          get_bytes: Optional[Callable] = None,
                          log: Log = print) -> dict:
    """Screenshot for every done game — resumable (existing files skip unless ``force``)."""
    from concurrent.futures import ThreadPoolExecutor

    get_json = get_json or _default_get_json
    get_bytes = get_bytes or _default_get

    with pc.manifest_lock(root, log=log):
        manifest = pc.load_manifest(root)
        targets = []
        for name, rec in manifest.get("games", {}).items():
            if rec.get("status") != "done":
                continue
            if only and only.lower() not in name.lower():
                continue
            game_dir = root / pc.GAMES_DIR / pc.safe_name(name)
            if game_dir.is_dir():
                targets.append((name, game_dir))
        targets.sort()
        counts: dict = {"existing": 0, "steam": 0, "wikidata": 0, "miss": 0, "fetched": 0}

        def work(item: tuple[str, Path]):
            name, game_dir = item
            return name, fetch_screenshot(game_dir, name, force=force,
                                          get_json=get_json, get_bytes=get_bytes)

        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            for name, rec in pool.map(work, targets):
                src = rec.get("source")
                if src == "existing":
                    counts["existing"] += 1
                elif src == "steam":
                    counts["steam"] += 1
                    counts["fetched"] += 1
                elif src == "wikidata":
                    counts["wikidata"] += 1
                    counts["fetched"] += 1
                else:
                    counts["miss"] += 1
                if rec.get("screenshot"):
                    log(f"{name}: {rec['screenshot']} ({src})")
                else:
                    log(f"{name}: no screenshot found")
        counts["games"] = len(targets)
        return counts
