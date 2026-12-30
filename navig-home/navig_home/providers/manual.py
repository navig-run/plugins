"""The honest fallback: a device NAVIG knows about but cannot drive yet.

``manual`` exists so an operator can inventory an unfamiliar appliance (the vacuum whose
brand nobody wrote down, a switch behind a vendor app with no API) without inventing a
provider that pretends. Status can still report it; control says exactly what is missing.
"""

from __future__ import annotations

from typing import Any

from navig_home.providers.base import ProviderError, Readiness

HINT = (
    "no control path is configured for this device: switch it to a real provider "
    "(ha, govee, tuya, miio, broadlink) with `navig home add ... --replace`"
)


def ready() -> Readiness:
    return Readiness("manual", True, "inventory only — no control path", HINT)


def state(device: Any) -> dict[str, Any]:
    return {
        "power": "unknown",
        "state": "manual",
        "online": None,
        "attributes": {},
        "note": "no provider is configured for this device",
    }


def power(device: Any, on: bool) -> dict[str, Any]:
    raise ProviderError(
        f"{getattr(device, 'id', '?')!r} is inventory-only — nothing can be switched", HINT)


def toggle(device: Any) -> dict[str, Any]:
    raise ProviderError(
        f"{getattr(device, 'id', '?')!r} is inventory-only — nothing can be toggled", HINT)


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    raise ProviderError(
        f"{getattr(device, 'id', '?')!r} is inventory-only — nothing can be set", HINT)


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    raise ProviderError(
        f"{getattr(device, 'id', '?')!r} is inventory-only — the vacuum cannot be driven",
        HINT,
    )
