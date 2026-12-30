"""Capability probe: which phones are attached or paired (``navig.capabilities``).

Lists devices through the same manager as ``navig mobile devices``; the probe runner's
timeout bounds a slow adb/usbmux. A missing toolchain is reported, not raised.
"""

from __future__ import annotations

from typing import Any


def probe() -> dict[str, Any]:
    from navig_mobile import tools
    from navig_mobile.engine.base import DeviceManager

    accounts: list[dict[str, Any]] = []
    try:
        infos = DeviceManager().list_devices()
    except Exception:  # noqa: BLE001 — no adb / no usbmux: report the toolchain instead
        infos = []
    for info in infos:
        name = info.name or info.model or info.udid
        accounts.append({
            "provider": info.platform.value,
            "id": info.udid,
            "label": name,
            "state": "connected",
            "next_step": f"navig mobile info -u {info.udid}",
        })
    notes = []
    if not infos:
        toolchain = tools.detect()
        ready = [p for p, ok in (("android", toolchain.android_ready),
                                 ("ios", toolchain.ios_ready)) if ok]
        notes.append("no device attached" + (f" (ready for: {', '.join(ready)})" if ready
                                             else "; run navig mobile doctor"))
    return {"accounts": accounts, "notes": notes}
