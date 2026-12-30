"""Doors: the links the show points viewers at — as a QR card or a code in
the character's bubble.

A door is ``{url, label, code}``. The show profile's ``doors`` are the show's
own pages; yours (a donation page, an event) go in
``~/.navig/obs-show/doors.json`` and win over the profile's:

    {"support": {"url": "https://…", "label": "SCAN // FUND THE SHOW", "code": "EXAMPLE.COM/SUPPORT"}}

The QR matrix is computed HERE (segno) and sent as rows of "0"/"1", so the
overlay carries no encoder and draws exactly what was encoded.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any



def qr_event() -> str:
    """The QR card's page event (show profile ``events.qr``)."""
    from navig_obs.show import profile as profile_mod

    return profile_mod.active().event("qr")


def profile_doors() -> dict[str, dict[str, str]]:
    from navig_obs.show import profile as profile_mod

    return {k: dict(v) for k, v in (profile_mod.active().get("doors") or {}).items()}


def doors_file() -> Path:
    from navig_obs.show.settings import state_dir

    return state_dir() / "doors.json"


def all_doors(path: Path | None = None) -> dict[str, dict[str, str]]:
    out = profile_doors()
    p = path or doors_file()
    try:
        extra = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        extra = {}
    if isinstance(extra, dict):
        for k, v in extra.items():
            if isinstance(v, dict) and str(v.get("url", "")).startswith(("https://", "http://")):
                out[str(k).lower()] = {"url": str(v["url"]), "label": str(v.get("label") or "SCAN"),
                                       "code": str(v.get("code") or "")}
    return out


def resolve(target: str, path: Path | None = None) -> dict[str, str]:
    """A door by name, or an ad-hoc URL (labelled with its host)."""
    doors = all_doors(path)
    key = target.lower()
    if key in doors:
        return doors[key]
    if target.startswith(("https://", "http://")):
        short = target.split("://", 1)[1].rstrip("/")
        return {"url": target, "label": "SCAN", "code": short.upper()}
    raise KeyError(target)


def qr_rows(url: str) -> list[str]:
    """The QR matrix as rows of "0"/"1" (medium error correction)."""
    try:
        import segno
    except ImportError as exc:  # pragma: no cover — a declared dependency
        raise RuntimeError("the QR door needs the 'segno' package (pip install segno)") from exc
    qr = segno.make(url, error="m", micro=False)
    return ["".join("1" if cell else "0" for cell in row) for row in qr.matrix]


def qr_payload(door: dict[str, str], ms: int = 0) -> dict[str, Any]:
    text = door["url"].split("://", 1)[-1].rstrip("/")
    return {"rows": qr_rows(door["url"]), "label": door["label"], "text": text, "ms": ms}
