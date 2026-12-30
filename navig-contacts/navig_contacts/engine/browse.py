"""Read-only browsing of a contact book, for a GUI.

The CLI reads a book by pinning it with :func:`navig_contacts.engine.db.use_book`,
which is module-global state: fine for a one-shot command, wrong inside a daemon
where two requests may want two books at once. Everything here takes an explicit
connection instead, and :func:`open_book_readonly` opens one that can neither
create a missing book nor write to an existing one.

The queries mirror ``navig contacts list | search | show | stats`` so the desktop
screen and the terminal agree on who is in the book and at which tier.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from navig_contacts.engine import db as db_mod

#: The tiers a contact can be filed at; ``verified`` means a phone that validated.
TIERS = ("verified", "email", "handle", "archive")

#: The book id that means the global book (``~/.navig/data/contacts.db``).
GLOBAL_BOOK = "global"

_LIVE = "COALESCE(c.is_deleted, 0) = 0 AND c.merged_into IS NULL"


class BookNotFound(LookupError):
    """The named book does not exist (unknown space, or no contacts.db in it)."""


def book_for(book: str | None) -> Path:
    """The file behind a book id: ``global``/empty, or a space name.

    Raises :class:`BookNotFound` for an unknown space, or one without a book.
    """
    if not book or book == GLOBAL_BOOK:
        path = db_mod.global_book_path()
    else:
        try:
            path = db_mod.resolve_space_dir(book) / db_mod.BOOK_FILENAME
        except ValueError as exc:
            raise BookNotFound(str(exc)) from exc
    if not path.is_file():
        raise BookNotFound(f"no contact book at {path}")
    return path


def open_book_readonly(path: Path) -> sqlite3.Connection:
    """Open a book read-only. A missing file raises; it is never created."""
    path = Path(path)
    if not path.is_file():
        raise BookNotFound(f"no contact book at {path}")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def list_books() -> list[dict[str, Any]]:
    """The global book plus every space that has one, each with its live count."""
    candidates: list[tuple[str, str, Path]] = [
        (GLOBAL_BOOK, "Global", db_mod.global_book_path())]
    try:
        from navig.spaces.resolver import discover_space_paths

        for name, cfg in sorted((discover_space_paths() or {}).items()):
            root = str(getattr(cfg, "path", "") or "")
            if root:
                candidates.append((name, name, Path(root) / db_mod.BOOK_FILENAME))
    except ImportError:  # standalone: only the global book exists
        pass

    books: list[dict[str, Any]] = []
    for book_id, label, path in candidates:
        if not path.is_file():
            continue
        try:
            with _closing(open_book_readonly(path)) as conn:
                count = _count_live(conn)
        except sqlite3.Error:
            count = None  # present but unreadable: listed, honestly without a count
        books.append({"id": book_id, "label": label, "count": count,
                      "kind": "global" if book_id == GLOBAL_BOOK else "space"})
    return books


def stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """Totals per tier and identifier kind — the numbers ``contacts stats`` prints."""
    tiers = {(t or "unclassified"): n for t, n in conn.execute(
        f"SELECT c.tier, COUNT(*) FROM contacts c WHERE {_LIVE} GROUP BY c.tier")}
    kinds = {k: n for k, n in conn.execute(
        "SELECT kind, COUNT(*) FROM contact_identifiers GROUP BY kind ORDER BY 2 DESC")}
    return {
        "total": _count_live(conn),
        "tiers": tiers,
        "identifiers": kinds,
        "routes": conn.execute("SELECT COUNT(*) FROM contact_routes").fetchone()[0],
        "name_variants": conn.execute("SELECT COUNT(*) FROM contact_aliases").fetchone()[0],
        "source_records": conn.execute("SELECT COUNT(*) FROM contact_sources").fetchone()[0],
    }


def list_page(conn: sqlite3.Connection, *, tier: str | None = None, q: str | None = None,
              offset: int = 0, limit: int = 50) -> dict[str, Any]:
    """One page of live contacts, optionally by tier and search, with the total."""
    if tier is not None and tier not in TIERS:
        raise ValueError(f"unknown tier {tier!r}; one of: {', '.join(TIERS)}")
    offset = max(0, int(offset))
    limit = max(1, min(200, int(limit)))

    where = [_LIVE]
    params: list[Any] = []
    if tier:
        where.append("c.tier = ?")
        params.append(tier)
    query = (q or "").strip()
    if query:
        where.append(f"c.id IN ({_SEARCH_IDS})")
        params.extend(_search_params(query))
    clause = " AND ".join(where)

    total = conn.execute(f"SELECT COUNT(*) FROM contacts c WHERE {clause}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT c.id, c.alias, c.display_name, c.tier, c.primary_phone, c.primary_email, "
        f"c.city, c.org FROM contacts c WHERE {clause} "
        f"ORDER BY c.display_name COLLATE NOCASE, c.alias LIMIT ? OFFSET ?",
        [*params, limit, offset]).fetchall()

    routes = _routes_for(conn, [r["id"] for r in rows])
    items = [{
        "alias": r["alias"], "display_name": r["display_name"], "tier": r["tier"],
        "primary_phone": r["primary_phone"], "primary_email": r["primary_email"],
        "city": r["city"], "org": r["org"], "routes": routes.get(r["id"], []),
    } for r in rows]
    return {"total": total, "offset": offset, "limit": limit, "items": items}


def detail(conn: sqlite3.Connection, alias: str) -> dict[str, Any] | None:
    """Everything known about one contact, or ``{"redirect": survivor}`` if merged away.

    ``None`` when no such contact exists.
    """
    from navig_contacts.engine.liveness import verdict_of

    alias = alias.lstrip("@")
    row = conn.execute(
        "SELECT * FROM contacts WHERE alias = ? COLLATE NOCASE "
        "AND COALESCE(is_deleted, 0) = 0", (alias,)).fetchone()
    if row is not None and row["merged_into"] is not None:
        row = None
    if row is None:
        moved = conn.execute(
            "SELECT s.alias FROM contacts v JOIN contacts s ON s.id = v.merged_into "
            "WHERE v.alias = ? COLLATE NOCASE", (alias,)).fetchone()
        return {"redirect": moved[0]} if moved else None

    cid = row["id"]
    routes = []
    for r in conn.execute(
            "SELECT network, address, priority, meta_json FROM contact_routes "
            "WHERE contact_id = ? ORDER BY priority", (cid,)):
        state, checked = verdict_of(r["meta_json"])
        routes.append({"network": r["network"], "address": r["address"],
                       "priority": r["priority"], "state": state, "checked": checked})
    identifiers = [dict(i) for i in conn.execute(
        "SELECT kind, value_norm, value_raw, is_primary, source_file "
        "FROM contact_identifiers WHERE contact_id = ? "
        "ORDER BY is_primary DESC, kind, value_norm", (cid,))]
    names = [a[0] for a in conn.execute(
        "SELECT name FROM contact_aliases WHERE contact_id = ? ORDER BY is_primary DESC, name",
        (cid,))]
    sources = [{"file": f, "records": n} for f, n in conn.execute(
        "SELECT source_file, COUNT(*) FROM contact_sources WHERE contact_id = ? "
        "GROUP BY source_file ORDER BY 2 DESC", (cid,))]
    # Books imported before the merged schema call the absorbed record `merged_uid`.
    log_cols = {r[1] for r in conn.execute("PRAGMA table_info(merge_log)")}
    merged = next((c for c in ("merged_alias", "merged_uid") if c in log_cols), None)
    merges = [dict(m) for m in conn.execute(
        f"SELECT id, created_at, {merged or 'NULL'} AS merged_alias, reason, key_kind, "
        f"key_value, undone_at FROM merge_log WHERE surviving_id = ? "
        f"ORDER BY created_at DESC", (cid,))] if log_cols else []

    fields = ("alias", "display_name", "tier", "primary_phone", "primary_email",
              "birthday", "org", "job_title", "city", "country", "default_network",
              "notes", "created_at", "updated_at")
    contact = {f: row[f] for f in fields if f in row.keys()}
    return {"contact": contact, "routes": routes, "identifiers": identifiers,
            "names": names, "sources": sources, "merges": merges}


# ── helpers ───────────────────────────────────────────────────

# The `contacts search` match, as an id subquery so it composes with tier + paging.
_SEARCH_IDS = """
    SELECT c2.id FROM contacts c2
      LEFT JOIN contact_aliases a ON a.contact_id = c2.id
      LEFT JOIN contact_identifiers i ON i.contact_id = c2.id
      LEFT JOIN contact_routes r ON r.contact_id = c2.id
     WHERE c2.display_name LIKE ? OR c2.alias = ? COLLATE NOCASE OR a.name LIKE ?
        OR (? IS NOT NULL AND a.name_key LIKE ?)
        OR i.value_norm = ? OR r.address = ?
"""


def _search_params(query: str) -> list[Any]:
    from navig_contacts.engine.identity import name_key, normalize_phone

    like = f"%{query}%"
    nk = name_key(query)
    key = f"%{nk}%" if nk else None
    e164, _reason = normalize_phone(query)
    ident = (e164 or query).strip().lower()
    return [like, query.lstrip("@"), like, key, key, ident, ident]


def _routes_for(conn: sqlite3.Connection, ids: list[int]) -> dict[int, list[dict[str, str]]]:
    if not ids:
        return {}
    out: dict[int, list[dict[str, str]]] = {}
    marks = ", ".join("?" * len(ids))
    for r in conn.execute(
            f"SELECT contact_id, network, address FROM contact_routes "
            f"WHERE contact_id IN ({marks}) ORDER BY priority", ids):
        out.setdefault(r["contact_id"], []).append(
            {"network": r["network"], "address": r["address"]})
    return out


def _count_live(conn: sqlite3.Connection) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM contacts c WHERE {_LIVE}").fetchone()[0]


class _closing:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self.conn

    def __exit__(self, *exc: object) -> None:
        self.conn.close()
