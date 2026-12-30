"""PJLink — the cross-vendor projector protocol on TCP 4352, stdlib only.

Commands are ASCII, prefixed ``%1`` (class 1) and terminated with CR::

    %1POWR 1        power on          %1POWR 0   power off     %1POWR ?   query
    %1INPT 31       input RGB 1       %1AVMT 30  mute off      %1LAMP ?   lamp hours
    %1ERST ?        error status      %1NAME ?   projector name

Replies echo the command: ``%1POWR=OK`` / ``%1POWR=1`` and ``ERR1..ERR4`` on refusal.
Some projectors set a PJLink password in their network menu: the greeting then is
``PJLINK 1 <8-char salt>``, and authentication is the first command prefixed with the
MD5 of ``salt + password`` (the scheme pypjlink implements). The password is read from the
field's ``token_env`` variable — never stored in the inventory.
"""

from __future__ import annotations

import hashlib
import re
import socket
from typing import Any

from navig_home.errors import NotConfigured
from navig_home.providers import base
from navig_home.providers.base import ProviderError, Readiness

PORT = 4352
DEFAULT_TIMEOUT = 4.0
MAX_GREETING = 32
MAX_RESPONSE = 128

POWER = {"0": "off", "1": "on", "2": "cooling", "3": "warm-up"}
POWER_CMD = {"on": "1", "off": "0"}
SOURCE_TYPES = {"rgb": "1", "video": "2", "digital": "3", "storage": "4", "network": "5"}
ERROR_WORDS = {"ERR1": "undefined command", "ERR2": "out of parameter",
               "ERR3": "unavailable time", "ERR4": "projector failure"}
MUTE = {"video": 1, "audio": 2, "all": 3}
ERROR_FLAGS = ("fan", "lamp", "temperature", "cover", "filter", "other")


def ready() -> Readiness:
    return Readiness("pjlink", True, f"TCP {PORT} — no extra package needed", "")


def _password(device: Any) -> str:
    variable = str(getattr(device, "token_env", "") or "").strip()
    if not variable:
        return ""
    return base.require_env(variable, "the projector's PJLink password")


class PjlinkSession:
    """One connection, greeting, optional password auth, then commands."""

    def __init__(self, host: str, *, port: int = PORT, password: str = "",
                 timeout: float = DEFAULT_TIMEOUT, connect: Any = None) -> None:
        self.host = host
        self.port = port
        self.password = password
        self.timeout = timeout
        self._sock: Any = None
        self._buffer = b""
        self._authenticated = False
        self._connect = connect or socket.create_connection

    # -- transport

    def connect(self) -> None:
        try:
            self._sock = self._connect((self.host, self.port), timeout=self.timeout)
        except OSError as exc:
            raise ProviderError(
                f"could not reach the projector at {self.host}:{self.port}: "
                f"{str(exc)[:160]}",
                "check the projector is on (or in network standby), has LAN control "
                "enabled, and its fixed IP",
            ) from exc
        greeting = self._read_until(b"\r", MAX_GREETING)
        if not greeting.startswith(b"PJLINK "):
            raise ProviderError(
                f"{self.host}:{self.port} is not speaking PJLink",
                "enable PJLink / network control on the projector, or use the "
                "Epson/other path",
            )
        security = greeting[7:8]
        if security == b"1":
            salt = greeting[9:17].decode("ascii", "replace")
            if not self.password:
                raise NotConfigured(
                    f"the projector at {self.host} requires a PJLink password",
                    "set the projector's network password and store it in an environment "
                    "variable named on the device with --token-env",
                )
            _auth = hashlib.md5((salt + self.password).encode("utf-8")).hexdigest()
            self._command("POWR", "?", prefix=_auth)
            self._authenticated = True
            return
        if security != b"0":
            raise ProviderError("the projector sent an unknown PJLink greeting",
                                "this may be a different control protocol")
        self._authenticated = True

    def _read_until(self, marker: bytes, limit: int) -> bytes:
        while marker not in self._buffer:
            if len(self._buffer) > limit:
                raise ProviderError("the projector sent an overlong reply",
                                    "PJLink replies are short; check the network")
            try:
                chunk = self._sock.recv(256)
            except OSError as exc:
                raise ProviderError(
                    f"the projector connection failed: {str(exc)[:160]}") from exc
            if not chunk:
                raise ProviderError("the projector closed the connection",
                                    "it may have gone to standby")
            self._buffer += chunk
        head, _, self._buffer = self._buffer.partition(marker)
        return head

    def _command(self, body: str, param: str = "?", *, prefix: str = "") -> dict[str, str]:
        if self._sock is None:
            raise ProviderError("the projector session is not open")
        payload = f"{prefix}%1{body} {param}\r".encode("ascii")
        try:
            self._sock.sendall(payload)
        except OSError as exc:
            raise ProviderError(f"could not send to the projector: {str(exc)[:160]}") from exc
        raw = self._read_until(b"\r", MAX_RESPONSE)
        text = raw.decode("ascii", "replace")
        if text.startswith("PJLINK ERRA"):
            raise ProviderError("the projector rejected the PJLink password",
                                "check the password stored in the device's token_env")
        if not text.startswith("%1") or "=" not in text:
            raise ProviderError(
                f"the projector replied with something unexpected: {text[:40]!r}",
                "this firmware may speak a vendor protocol instead of PJLink")
        name, _, value = text[2:].partition("=")
        if name.upper() != body:
            raise ProviderError(
                f"the projector answered {name!r} when {body!r} was asked",
                "check for another client talking to the projector")
        if value in ERROR_WORDS:
            raise ProviderError(
                f"the projector refused {body} {param}: {ERROR_WORDS[value]}",
                "check the projector state (cooling/warming up) and the input number")
        return {"command": body.upper(), "value": value}

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
                self._buffer = b""

    def __enter__(self) -> "PjlinkSession":
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- commands

    def query(self, body: str) -> str:
        return self._command(body, "?")["value"]

    def set(self, body: str, param: str) -> str:
        return self._command(body, param)["value"]

    def power_state(self) -> str:
        return POWER.get(self.query("POWR"), "unknown")

    def set_power(self, on: bool) -> str:
        return self.set("POWR", "1" if on else "0")

    def input_state(self) -> str:
        return self.query("INPT")

    def set_input(self, source: str, number: int) -> str:
        key = source.strip().lower()
        if key not in SOURCE_TYPES:
            raise ProviderError(
                f"unknown input source {source!r}",
                "sources: RGB, VIDEO, DIGITAL, STORAGE, NETWORK (e.g. input DIGITAL 1)")
        if not 1 <= int(number) <= 9:
            raise ProviderError(f"input number must be 1–9, got {number}")
        return self.set("INPT", SOURCE_TYPES[key] + str(int(number)))

    def mute_state(self) -> str:
        return self.query("AVMT")

    def set_mute(self, what: str, on: bool) -> str:
        key = what.strip().lower()
        if key not in MUTE:
            raise ProviderError(f"unknown mute target {what!r}", "video|audio|all")
        return self.set("AVMT", str(MUTE[key]) + ("1" if on else "0"))

    def lamp_state(self) -> list[tuple[int, bool]]:
        parts = self.query("LAMP").split()
        lamps: list[tuple[int, bool]] = []
        for index in range(0, len(parts) - 1, 2):
            try:
                lamps.append((int(parts[index]), bool(int(parts[index + 1]))))
            except ValueError:
                continue
        return lamps

    def error_state(self) -> dict[str, str]:
        raw = self.query("ERST")
        names = {0: "ok", 1: "warning", 2: "error"}
        return {flag: names.get(int(value), "unknown")
                for flag, value in zip(ERROR_FLAGS, raw) if value.isdigit()}

    def name(self) -> str:
        try:
            return self.query("NAME")
        except ProviderError:
            return ""

    def manufacturer(self) -> str:
        try:
            return self.query("INF1")
        except ProviderError:
            return ""

    def model(self) -> str:
        try:
            return self.query("INF2")
        except ProviderError:
            return ""


def _session(device: Any) -> PjlinkSession:
    host = str(getattr(device, "address", "") or "").strip()
    if not host:
        raise NotConfigured("the projector device has no address",
                            "add it with --address <projector ip>")
    if host.count(":") == 1:  # address may be ip:port
        host, _, port_text = host.partition(":")
        try:
            port = int(port_text)
        except ValueError:
            port = PORT
    else:
        port = PORT
    return PjlinkSession(host, port=port, password=_password(device))


def state(device: Any) -> dict[str, Any]:
    with _session(device) as session:
        return _state_from(session)


def _state_from(session: PjlinkSession) -> dict[str, Any]:
    power_state = session.power_state()
    result: dict[str, Any] = {
        "power": power_state,
        "state": power_state,
        "online": True,
        "attributes": {"input": session.input_state(), "mute": session.mute_state()},
    }
    lamps = session.lamp_state()
    if lamps:
        result["attributes"]["lamp_hours"] = [hours for hours, _on in lamps]
    errors = session.error_state()
    if errors:
        result["attributes"]["errors"] = errors
    name = session.name()
    if name:
        result["attributes"]["name"] = name
    return result


def power(device: Any, on: bool) -> dict[str, Any]:
    with _session(device) as session:
        return _power_from(session, on)


def _power_from(session: PjlinkSession, on: bool) -> dict[str, Any]:
    session.set_power(on)
    return {"provider": "pjlink", "address": session.host,
            "power": "on" if on else "off"}


def toggle(device: Any) -> dict[str, Any]:
    with _session(device) as session:
        current = session.power_state()
        if current not in ("on", "off"):
            raise ProviderError(
                f"the projector is {current}; a toggle is unsafe now",
                "wait for it to settle, or use `navig home projector on|off`")
        session.set_power(current != "on")
    return {"provider": "pjlink", "power": "off" if current == "on" else "on"}


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    unsupported = sorted(set(command) - {"power"})
    if unsupported:
        raise ProviderError(
            f"the PJLink provider cannot set: {', '.join(unsupported)}",
            "use `navig home projector <id> input|mute` for those, or power on/off")
    if "power" not in command:
        raise ProviderError("nothing to set", "e.g. `navig home projector on <id>`")
    return power(device, bool(command["power"]))


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    raise ProviderError("a projector is not a vacuum",
                        "point the command at the vacuum's device id")


def parse_input(value: str) -> tuple[str, int]:
    """Accept ``digital 1``, ``digital1``, ``hdmi1`` or the raw PJLink code ``31``."""
    text = str(value or "").strip().lower()
    if not text:
        raise ProviderError("input needs a value", "e.g. `navig home projector <id> input hdmi1`")
    if text.isdigit() and len(text) == 2:
        source = {"1": "rgb", "2": "video", "3": "digital", "4": "storage",
                  "5": "network"}.get(text[0], "")
        if not source:
            raise ProviderError(f"could not read input {value!r}",
                                "use a source digit 1–5 then 1–9, e.g. 31")
        return source, int(text[1])
    aliases = {"hdmi": "digital", "displayport": "digital", "dp": "digital",
               "vga": "rgb", "component": "video", "usb": "storage"}
    for word, number in re.findall(r"([a-z]+)\s*([1-9])", text):
        source = aliases.get(word, word)
        if source not in SOURCE_TYPES:
            raise ProviderError(
                f"unknown input source {word!r}",
                "sources: rgb, video, digital (hdmi), storage (usb), network")
        return source, int(number)
    if text in SOURCE_TYPES:
        raise ProviderError(f"input {value!r} needs a number", "e.g. input digital 1")
    raise ProviderError(f"could not read input {value!r}",
                        "examples: digital 1, hdmi2, rgb 1, 31")


def projector_action(device: Any, action: str, value: str = "") -> dict[str, Any]:
    """Implement the `navig home projector <id> <action>` surface (one connection)."""
    wanted = str(action or "").strip().lower()
    with _session(device) as session:
        if wanted == "status":
            return {"provider": "pjlink", "device": getattr(device, "id", ""),
                    "state": _state_from(session)}
        if wanted == "on":
            return _power_from(session, True)
        if wanted == "off":
            return _power_from(session, False)
        if wanted == "input":
            if not value:
                return {"provider": "pjlink", "input": session.input_state()}
            source, number = parse_input(value)
            return {"provider": "pjlink", "input": session.set_input(source, number)}
        if wanted in ("mute", "unmute"):
            target = value.strip().lower() or "all"
            return {"provider": "pjlink", "mute": session.set_mute(target, wanted == "mute")}
        if wanted == "lamp":
            lamps = session.lamp_state()
            return {"provider": "pjlink",
                    "lamps": [{"hours": hours, "on": on} for hours, on in lamps]}
        if wanted == "errors":
            return {"provider": "pjlink", "errors": session.error_state()}
        if wanted == "name":
            return {"provider": "pjlink", "name": session.name(),
                    "manufacturer": session.manufacturer(), "model": session.model()}
    raise ProviderError(
        f"unknown projector action {action!r}",
        "one of: status, on, off, input, mute, unmute, lamp, errors, name")
