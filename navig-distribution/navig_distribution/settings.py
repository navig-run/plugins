"""The module settings the OS Settings page writes — read in one place.

``plugin.py`` declares ``default_mode``, ``stale_days`` and ``auto_mirror_receipts``;
the OS persists the form under ``apps.distribution.settings`` in NAVIG's global
config. Before this module nothing read them, so the page changed nothing.

Every value is coerced and clamped: a hand-edited config can store the string
``"false"`` or ``"9999"``, and neither may widen automation or disable the
staleness gate. An unreadable config degrades to the defaults — the defaults are
the conservative choice, so a failed read can never loosen a rule.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

DEFAULTS: dict[str, Any] = {
    "default_mode": "approval",
    "stale_days": 120,
    "auto_mirror_receipts": True,
}
STALE_MIN, STALE_MAX = 14, 365
_MODES = {"manual", "approval"}


def _coerce_bool(value: Any, default: bool) -> bool:
    try:
        from navig.core.coerce import coerce_bool

        return bool(coerce_bool(value, default=default))
    except Exception:  # noqa: BLE001 — standalone plugin without navig's helper
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"1", "true", "yes", "on"}:
                return True
            if lowered in {"0", "false", "no", "off"}:
                return False
        return default


def normalise(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Defaults overlaid with the stored values, each coerced into its legal range."""
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    mode = str(raw.get("default_mode") or DEFAULTS["default_mode"]).strip().lower()
    out["default_mode"] = mode if mode in _MODES else DEFAULTS["default_mode"]
    try:
        days = int(float(raw.get("stale_days", DEFAULTS["stale_days"])))
    except (TypeError, ValueError):
        days = DEFAULTS["stale_days"]
    out["stale_days"] = max(STALE_MIN, min(STALE_MAX, days))
    out["auto_mirror_receipts"] = _coerce_bool(
        raw.get("auto_mirror_receipts", DEFAULTS["auto_mirror_receipts"]),
        DEFAULTS["auto_mirror_receipts"])
    return out


def load() -> dict[str, Any]:
    """The live settings (fresh read each call — the page may have just changed them)."""
    try:
        from navig.core import Config

        stored = Config().get("apps.distribution.settings", {}, scope="global")
    except Exception as exc:  # noqa: BLE001 — no navig config: conservative defaults
        logger.debug("distribution: settings unavailable (%s); using defaults", exc)
        stored = {}
    return normalise(stored if isinstance(stored, dict) else {})
