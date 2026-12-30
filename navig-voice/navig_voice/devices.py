"""Speaker profiles: which speaker, which microphone, what it may do.

Profiles live at ``plugins.voice.devices`` in NAVIG's config, one entry per speaker,
written through the plugin settings writer. What a *test* observed is not configuration: it
goes to ``voice/device-evidence.json`` with a timestamp and a binding to the audio setup it
was observed on, so unplugging the speaker or denying the microphone makes it stale.

Three modes, never confused with one another:

* ``companion`` — a microphone and speaker of THIS computer (the Capsula may be the
  Bluetooth speaker). It says nothing about the Capsula's own microphone.
* ``simulated`` — fixture audio through the production routing and policy.
* ``native`` — the assistant on the Capsula itself. No supported access exists on the stock
  firmware, so a profile cannot be created in this mode today.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import secrets
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from navig_voice import paths
from navig_voice.i18n import LANGUAGES
from navig_voice.locking import FileLock
from navig_voice.store import read_json, write_json

SCHEMA = 1
MODES = ("companion", "simulated", "native")
KINDS = ("capsula", "generic")
#: What a speaker may be allowed to do. Time, help and language switching are always on.
CAPABILITIES = ("notes", "timers", "home", "pc", "media", "chat")
DEFAULT_ALLOW = ("notes", "timers")
WAKE_POLICIES = ("push-to-talk", "wake-word")
EVIDENCE_MAX_AGE = timedelta(days=30)

_ID_RE = re.compile(r"^dev-[a-z0-9]{8}$")


class DeviceError(RuntimeError):
    """A profile problem with a stable code and the exact way out."""

    def __init__(self, message: str, *, code: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.hint = hint


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def host_id() -> str:
    """An opaque id for this computer and account; never the name itself."""
    who = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    return hashlib.sha256(f"{platform.node()}|{who}".encode()).hexdigest()[:12]


@dataclass(frozen=True)
class DeviceProfile:
    """One speaker as the owner configured it."""

    id: str
    label: str = "VK Capsula"
    kind: str = "capsula"
    mode: str = "companion"
    room: str = ""
    host: str = ""
    input_id: str = ""
    input_name: str = ""
    output_id: str = ""
    output_name: str = ""
    language: str = "auto"
    wake: str = "push-to-talk"
    allow: tuple[str, ...] = DEFAULT_ALLOW
    #: ``provider:model`` for spoken questions; empty means NAVIG's own routing.
    chat_model: str = ""
    #: The owner agreed that the text of a question may leave this computer.
    cloud_chat: bool = False
    volume_limit: float = 0.5
    autostart: bool = False
    enabled: bool = True
    revoked: bool = False
    #: The navig-home inventory entry this speaker is, when the owner linked one.
    inventory_ref: str = ""
    expires_at: str = ""
    created_at: str = ""
    updated_at: str = ""
    revision: int = 0
    schema: int = SCHEMA
    #: Keys a newer version wrote. Kept on save, never interpreted.
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        extra = data.pop("extra")
        data["allow"] = list(self.allow)
        return {**extra, **data}

    @classmethod
    def from_dict(cls, raw: Any) -> "DeviceProfile":
        """Validate a stored profile; raises :class:`DeviceError` naming the field."""
        if not isinstance(raw, dict):
            raise _malformed("the profile is not a mapping")
        if int_or(raw.get("schema"), SCHEMA) > SCHEMA:
            raise DeviceError(
                "this speaker was configured by a newer navig-voice",
                code="newer_schema", hint="update navig-voice, then try again",
            )
        known = {f.name for f in fields(cls)} - {"extra"}
        values = {k: v for k, v in raw.items() if k in known and v is not None}
        values["extra"] = {k: v for k, v in raw.items() if k not in known}
        values["schema"] = SCHEMA
        for name in ("cloud_chat", "autostart", "enabled", "revoked"):
            if name in values:
                values[name] = _strict_bool(name, values[name])
        if not _ID_RE.match(str(values.get("id") or "")):
            raise _malformed("its id is not a speaker id")
        for name, options in (("mode", MODES), ("kind", KINDS), ("wake", WAKE_POLICIES),
                              ("language", ("auto", *LANGUAGES))):
            if name in values and values[name] not in options:
                raise _malformed(f"{name} must be one of: {', '.join(options)}")
        allow = values.get("allow", DEFAULT_ALLOW)
        if not isinstance(allow, (list, tuple)) or any(a not in CAPABILITIES for a in allow):
            raise _malformed(f"allow may only hold: {', '.join(CAPABILITIES)}")
        values["allow"] = tuple(dict.fromkeys(allow))
        try:
            limit = float(values.get("volume_limit", 0.5))
        except (TypeError, ValueError):
            raise _malformed("volume_limit must be a number") from None
        if not 0.05 <= limit <= 1.0:
            raise _malformed("volume_limit must be between 0.05 and 1")
        values["volume_limit"] = limit
        values["revision"] = int_or(values.get("revision"), 0)
        for f in fields(cls):
            if f.type == "str" and f.name in values:
                values[f.name] = " ".join(str(values[f.name]).split())[:200]
        return cls(**values)

    def blocked(self) -> DeviceError | None:
        """Why this speaker must not listen or act right now, if anything stops it."""
        if self.revoked:
            return DeviceError(f"{self.label} was revoked", code="revoked",
                               hint="run setup again to pair it")
        if not self.enabled:
            return DeviceError(f"{self.label} is turned off", code="disabled",
                               hint=f"navig assistant devices enable {self.id}")
        if self.expires_at:
            try:
                expiry = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
            except ValueError:
                expiry = datetime.min.replace(tzinfo=timezone.utc)
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if expiry <= datetime.now(timezone.utc):
                return DeviceError(f"the pairing of {self.label} has expired", code="expired",
                                   hint=f"navig assistant devices repair {self.id}")
        if self.host and self.host != host_id():
            return DeviceError(
                f"{self.label} was set up on another computer or account", code="other_host",
                hint=f"on this computer: navig assistant devices repair {self.id}",
            )
        return None


def int_or(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _strict_bool(name: str, value: Any) -> bool:
    """``navig config set … false`` stores the string "false": never read it as true."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off", ""):
        return False
    raise _malformed(f"{name} must be true or false")


def _malformed(why: str) -> DeviceError:
    return DeviceError(f"this speaker's settings are damaged: {why}", code="malformed",
                       hint="fix plugins.voice.devices in the NAVIG config, or remove the speaker")


class DeviceStore:
    """Every configured speaker. A write touches exactly one entry."""

    def _raw(self) -> dict[str, Any]:
        """Read from disk each time: a long-lived gateway must see a CLI's change."""
        from navig_sdk.files import ConfigReadError, load_yaml_for_update  # noqa: PLC0415

        try:
            data = load_yaml_for_update(paths.config_root() / "config.yaml")
        except (ConfigReadError, OSError) as exc:
            raise DeviceError(f"the NAVIG config cannot be read: {exc}", code="config_unreadable",
                              hint="navig config validate") from exc
        node: Any = data
        for key in ("plugins", "voice", "devices"):
            node = node.get(key) if isinstance(node, dict) else None
            if node is None:
                return {}
        if not isinstance(node, dict):
            raise _malformed("plugins.voice.devices is not a mapping")
        return dict(node)

    def all(self) -> tuple[list[DeviceProfile], dict[str, DeviceError]]:
        """Readable profiles, and the problem of each unreadable one."""
        good: list[DeviceProfile] = []
        bad: dict[str, DeviceError] = {}
        for key, raw in self._raw().items():
            try:
                profile = DeviceProfile.from_dict(raw)
                if profile.id != key:
                    raise _malformed("its id does not match its key")
                good.append(profile)
            except DeviceError as exc:
                bad[str(key)] = exc
        return good, bad

    def get(self, device_id: str) -> DeviceProfile:
        raw = self._raw()
        if device_id not in raw:
            raise DeviceError(f"no speaker has the id '{device_id}'", code="not_found",
                              hint="navig assistant devices list")
        return DeviceProfile.from_dict(raw[device_id])

    def save(self, profile: DeviceProfile) -> DeviceProfile:
        """Write one profile. A stale *revision* is refused, never merged."""
        with FileLock(paths.voice_dir() / "devices.lock"):
            raw = self._raw()
            current = raw.get(profile.id)
            have = int_or(current.get("revision"), 0) if isinstance(current, dict) else 0
            if have != profile.revision:
                raise DeviceError(
                    f"{profile.label} was changed somewhere else in the meantime",
                    code="conflict", hint="open its settings again and repeat the change",
                )
            stamp = now_iso()
            saved = DeviceProfile.from_dict(replace(
                profile, revision=have + 1, updated_at=stamp,
                created_at=profile.created_at or stamp,
            ).as_dict())
            raw[profile.id] = saved.as_dict()
            self._write(raw)
        return saved

    def update(self, device_id: str, **changes: Any) -> DeviceProfile:
        return self.save(replace(self.get(device_id), **changes))

    def remove(self, device_id: str) -> bool:
        with FileLock(paths.voice_dir() / "devices.lock"):
            raw = self._raw()
            if raw.pop(device_id, None) is None:
                return False
            self._write(raw)
        Evidence().forget(device_id)
        return True

    def _write(self, raw: dict[str, Any]) -> None:
        from navig_sdk import settings  # noqa: PLC0415

        try:
            settings.set("voice", "devices", raw)
        except Exception as exc:  # noqa: BLE001 - any writer failure means "not saved"
            raise DeviceError(f"the settings were not saved: {exc}", code="write_failed",
                              hint="nothing was changed; free the config file and retry") from exc
        if self._raw() != raw:
            raise DeviceError("the settings were changed while saving", code="conflict",
                              hint="run the command again")


def new_id() -> str:
    return f"dev-{secrets.token_hex(4)}"


class Evidence:
    """What was actually observed, when, and on which audio setup."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or paths.voice_dir() / "device-evidence.json"

    def record(self, device_id: str, check: str, *, ok: bool, binding: str, detail: str = "") -> None:
        with FileLock(self.path.with_suffix(".lock")):
            data = read_json(self.path)
            data.setdefault(device_id, {})[check] = {
                "ok": ok, "at": now_iso(), "binding": binding, "detail": detail,
            }
            write_json(self.path, data)

    def get(self, device_id: str, check: str, *, binding: str) -> dict[str, Any] | None:
        """The observation, or None when there is none that still applies."""
        item = (read_json(self.path).get(device_id) or {}).get(check)
        if not isinstance(item, dict) or item.get("binding") != binding:
            return None
        try:
            at = datetime.fromisoformat(str(item.get("at")).replace("Z", "+00:00"))
        except ValueError:
            return None
        return item if datetime.now(timezone.utc) - at <= EVIDENCE_MAX_AGE else None

    def forget(self, device_id: str) -> None:
        with FileLock(self.path.with_suffix(".lock")):
            data = read_json(self.path)
            if data.pop(device_id, None) is not None:
                write_json(self.path, data)


__all__ = [
    "CAPABILITIES", "DEFAULT_ALLOW", "DeviceError", "DeviceProfile", "DeviceStore",
    "Evidence", "KINDS", "MODES", "WAKE_POLICIES", "host_id", "new_id", "now_iso",
]
