"""navig_cabinet.search — a library search over the cabinet, for other parts of NAVIG.

The agent's unified search (core ``search_all``) calls this; it must never import the
CLI command module. Same rules as the deck routes: metadata and a short snippet around
the hit only — never the full OCR text — and a passphrase-locked cabinet is searched
only while it is unlocked in this process (``POST /cabinet/unlock``).

Returns a status so the caller can say WHY nothing came back:
``{"status": "ok" | "locked" | "missing", "items": [...]}``.
"""

from __future__ import annotations

from typing import Any


def search(query: str, limit: int = 10) -> dict[str, Any]:
    from .deck_routes import Locked, _open, _snippet

    terms = [t.casefold() for t in (query or "").split() if t]
    if not terms:
        return {"status": "ok", "items": []}
    try:
        cab = _open()
    except FileNotFoundError:
        return {"status": "missing", "items": []}
    except Locked:
        return {"status": "locked", "items": []}
    try:
        out: list[dict[str, Any]] = []
        for it in cab.items():
            hay = " ".join(
                [it.title, it.original_name, it.category, " ".join(it.tags),
                 it.issuer or "", it.notes or "", it.text]
            ).casefold()
            if not all(t in hay for t in terms):
                continue
            out.append(
                {
                    "id": it.id,
                    "title": it.title,
                    "category": it.category,
                    "snippet": _snippet(it.text, terms[0]) or (it.notes or "")[:120],
                    "expires": it.expires,
                }
            )
            if len(out) >= limit:
                break
        return {"status": "ok", "items": out}
    finally:
        cab.close()
