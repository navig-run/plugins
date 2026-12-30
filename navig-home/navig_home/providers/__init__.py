"""Provider registry — one vocabulary, many ways to reach a device.

The inventory names a provider per device; this module turns that name into the module
that implements it, and exposes the small, shared surface every provider answers:

``ready()`` · ``state(device)`` · ``power(device, on)`` · ``toggle(device)`` ·
``apply(device, normalized_command)`` · ``vacuum_action(device, action)``.

An optional provider whose extra is not installed is *not ready* — it raises a
:class:`NotConfigured` carrying the exact ``pip install`` line, never an ImportError.
"""

from __future__ import annotations

from types import ModuleType
from typing import Any

from navig_home.errors import NotConfigured
from navig_home.providers import (
    alexa,
    broadlink,
    dreo,
    govee,
    ha,
    lefant,
    lg,
    manual,
    miio,
    pjlink,
    somneo,
    tuya,
    tv,
    vesync,
)
from navig_home.providers.base import ProviderError, Readiness

PROVIDERS: dict[str, ModuleType] = {
    "ha": ha,
    "govee": govee,
    "tuya": tuya,
    "miio": miio,
    "broadlink": broadlink,
    "dreo": dreo,
    "vesync": vesync,
    "somneo": somneo,
    "pjlink": pjlink,
    "lefant": lefant,
    "lg": lg,
    "alexa": alexa,
    "tv": tv,
    "manual": manual,
}

#: Display order for the readiness table: this home's devices first,
#: then the optional/brand routes, and the honest fallback last.
ORDER = ("govee", "tv", "alexa", "ha", "dreo", "vesync", "somneo", "pjlink", "lg", "tuya", "lefant",
         "miio", "broadlink", "manual")

__all__ = [
    "ORDER",
    "PROVIDERS",
    "ProviderError",
    "Readiness",
    "apply",
    "provider_for",
    "power",
    "readiness",
    "require",
    "state",
    "toggle",
    "vacuum_action",
]


def provider_for(device: Any) -> ModuleType:
    name = str(getattr(device, "provider", "") or "")
    module = PROVIDERS.get(name)
    if module is None:
        raise NotConfigured(
            f"device {getattr(device, 'id', '?')!r} names an unknown provider {name!r}",
            f"known providers: {', '.join(ORDER)}",
        )
    return module


def readiness() -> list[Readiness]:
    """Every provider's current readiness, in display order."""
    result: list[Readiness] = []
    for name in ORDER:
        module = PROVIDERS[name]
        try:
            result.append(module.ready())
        except Exception as exc:  # noqa: BLE001 - a provider must never take the table down
            result.append(Readiness(name, False, f"readiness check failed: {exc}",
                                    "this is a bug — report it"))
    return result


def require(device: Any) -> ModuleType:
    """The provider module for this device, or a configuration error naming the fix."""
    module = provider_for(device)
    readiness_state = module.ready()
    if not readiness_state.ready:
        raise NotConfigured(
            f"the {readiness_state.provider} provider cannot control "
            f"{getattr(device, 'id', '?')!r}: {readiness_state.detail}",
            readiness_state.hint,
        )
    return module


def state(device: Any) -> dict[str, Any]:
    return provider_for(device).state(device)


def power(device: Any, on: bool) -> dict[str, Any]:
    return require(device).power(device, on)


def toggle(device: Any) -> dict[str, Any]:
    return require(device).toggle(device)


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    return require(device).apply(device, command)


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    return require(device).vacuum_action(device, action)
