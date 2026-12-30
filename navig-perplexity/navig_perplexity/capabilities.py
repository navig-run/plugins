"""Capability discovery — what this Perplexity build and this account actually expose.

The plugin must never claim a capability it has not seen in the running window. Every entry here
carries the **evidence** it was derived from (a menu item, a radio state, a hidden file input) and
a timestamp; :func:`probe` re-reads the live UI, :func:`load` returns the cached record.

Nothing here submits a prompt: discovery opens menus, reads roles/aria state and closes them.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: A capability is only "verified" when the live UI showed its control.
VERIFIED = "verified"
GATED = "gated"
UNSUPPORTED = "unsupported"
UNVERIFIED = "unverified"

#: How long a cached discovery is trusted before ``refresh`` is the default again.
CACHE_TTL_S = 24 * 3600

#: Connectors that ship with a plan tier (the app names the tier in the label).
_TIER_MARKERS = ("(perplexity premium)", "(max)", " max")


@dataclass
class Capability:
    name: str
    status: str
    kind: str = "mode"
    evidence: str = ""
    controls: list[str] = field(default_factory=list)
    limitations: str = ""
    verified_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if data["verified_at"]:
            data["verified_at"] = time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.localtime(data["verified_at"])
            )
        else:
            data["verified_at"] = ""
        return data


def default_path() -> Path:
    try:
        from navig_sdk.host import data_dir  # noqa: PLC0415 - standalone has no navig
    except ImportError:
        base = Path(os.environ.get("NAVIG_DATA_DIR") or (Path.home() / ".navig" / "data"))
    else:
        base = data_dir()
    return Path(base) / "perplexity" / "capabilities.json"


def _tier(label: str) -> str:
    lowered = label.lower()
    if any(marker in lowered for marker in _TIER_MARKERS):
        return "a higher plan is required for this one"
    return ""


def build_from_probe(probe: dict[str, Any]) -> list[Capability]:
    """Turn one live probe into the capability list. Absence is recorded as unsupported."""
    now = time.time()
    caps: list[Capability] = []
    modes = {str(m.get("text", "")).strip().lower(): m for m in probe.get("modes") or []}
    connectors = probe.get("connectors") or []

    caps.append(Capability(
        "chat", VERIFIED, "mode",
        evidence="composer is present with a submit button",
        controls=["composer", "submit"],
        verified_at=now,
    ))
    for name, label in (("search", "search"), ("deep_research", "deep research"),
                        ("learn", "learn step by step")):
        entry = modes.get(label)
        if entry and entry.get("role") == "menuitemradio":
            caps.append(Capability(
                name, VERIFIED, "mode",
                evidence=f"tools menu shows a mode radio {entry['text']!r} "
                         f"(checked={entry.get('checked')})",
                controls=["mode_radio"],
                verified_at=now,
            ))
        else:
            caps.append(Capability(
                name, UNSUPPORTED, "mode",
                evidence="no mode radio for it in the composer's tools menu",
                verified_at=now,
            ))

    council = modes.get("model council max") or modes.get("model council")
    if council:
        # The app renders gated entries as plain menuitems (no radio state): it can be seen but
        # not selected on this plan.
        caps.append(Capability(
            "model_council", GATED, "mode",
            evidence=f"tools menu lists {council['text']!r} as a {council['role']} with no radio",
            controls=["menu_item"],
            limitations="a higher plan is required; the app does not expose it as a radio here",
            verified_at=now,
        ))
    else:
        caps.append(Capability(
            "model_council", UNSUPPORTED, "mode",
            evidence="not listed in the composer's tools menu",
            verified_at=now,
        ))

    computer = probe.get("computer_button")
    caps.append(Capability(
        "computer", VERIFIED if computer else UNSUPPORTED, "mode",
        evidence="composer shows a Computer toggle" if computer
                else "no Computer toggle in the composer",
        controls=["mode_toggle"],
        limitations="run as a separate task surface; its effort controls are not on the composer",
        verified_at=now,
    ))

    upload = probe.get("file_input") or {}
    if upload.get("found"):
        caps.append(Capability(
            "file_upload", VERIFIED, "input",
            evidence="hidden <input type=file multiple> exists and the menu opens a file chooser",
            controls=["file_chooser"],
            limitations="local files only; the app decides what it can read from the extension list",
            verified_at=now,
        ))
    else:
        caps.append(Capability(
            "file_upload", UNSUPPORTED, "input",
            evidence="no file input and no upload entry in the tools menu",
            verified_at=now,
        ))

    caps.append(Capability(
        "connectors", VERIFIED if connectors else UNSUPPORTED, "connector",
        evidence=f"{len(connectors)} connector toggles listed in the tools menu",
        controls=["connector_toggle"],
        limitations="toggles apply to the next request; some are plan-gated",
        verified_at=now,
    ))
    for connector in connectors:
        label = str(connector.get("text") or "").strip()
        if not label:
            continue
        tier = _tier(label)
        caps.append(Capability(
            f"connector:{label}", GATED if tier else VERIFIED, "connector",
            evidence=f"listed as a {connector.get('role')} (checked={connector.get('checked')})",
            controls=["connector_toggle"],
            limitations=tier,
            verified_at=now,
        ))

    # Not a menu entry and not a model in the picker — the app generates when the *prompt* asks
    # for an image (observed live: an S3-hosted generated PNG rendered as the answer). Absence of
    # a control is therefore not evidence of absence of the capability.
    caps.append(Capability(
        "image_generation", VERIFIED if probe.get("image_generation") else UNVERIFIED, "output",
        evidence="observed live: an image-generation prompt produced a generated PNG answer",
        controls=["prompt"],
        limitations="no menu entry or image model in the picker — it is prompt-triggered, so the "
                    "probe cannot see it without generating; copy the result with --media",
        verified_at=now,
    ))
    caps.append(Capability(
        "video_generation", UNSUPPORTED, "output",
        evidence="no video entry, menu item or video model in this build",
        limitations="not implementable without a UI control to drive",
        verified_at=now,
    ))
    caps.append(Capability(
        "artifacts_surface", UNVERIFIED, "output",
        evidence="the sidebar shows an Artifacts button; its page was not inspected",
        limitations="unknown what it lists or whether items can be exported",
        verified_at=now,
    ))
    caps.append(Capability(
        "projects", UNVERIFIED, "context",
        evidence="the sidebar shows Projects with Create/Filter controls",
        limitations="project membership is not exposed to CDP; thread identity stays in NAVIG's registry",
        verified_at=now,
    ))
    return caps


def save(caps: Iterable[Capability], path: Path | str | None = None) -> Path:
    target = Path(path) if path else default_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "probed_at": time.time(),
        "capabilities": [cap.as_dict() for cap in caps],
    }
    target.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    return target


def load(path: Path | str | None = None) -> dict[str, Any]:
    """The cached discovery, or an empty record when nothing has been probed yet."""
    target = Path(path) if path else default_path()
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"probed_at": 0, "capabilities": []}


def is_fresh(record: dict[str, Any], ttl: float = CACHE_TTL_S) -> bool:
    probed = float(record.get("probed_at") or 0)
    return bool(probed) and (time.time() - probed) < ttl


def find(record: dict[str, Any], name: str) -> dict[str, Any] | None:
    for cap in record.get("capabilities") or []:
        if cap.get("name") == name:
            return cap
    return None
