"""Fire TV and Android TV over the local network, through ``navig-tv`` (ADB).

``address`` is the TV. ADB debugging must be on, and the first connection has to be
accepted once on the TV's screen.
"""

from __future__ import annotations

from typing import Any

from navig_home.errors import NotConfigured
from navig_home.providers import base
from navig_home.providers.base import ProviderError, Readiness

INSTALL_HINT = 'pip install "navig-home[tv]"'
DEBUGGING_HINT = (
    "on the TV: Settings → My Fire TV → Developer Options → ADB Debugging on, "
    "then accept the question it shows"
)
KEYS = {"play": "play", "pause": "pause", "stop": "stop", "next": "next", "previous": "prev",
        "home": "home", "back": "back", "mute": "mute"}


def _adb() -> Any:
    if not base.installed("navig_tv"):
        raise NotConfigured("the TV connector is not installed", INSTALL_HINT)
    from navig_tv import adb  # noqa: PLC0415 - optional

    return adb


def ready() -> Readiness:
    try:
        adb = _adb()
    except NotConfigured as exc:
        return Readiness("tv", False, str(exc), exc.hint)
    try:
        adb.adb_path()
    except adb.TvError:
        return Readiness("tv", False, "adb is not installed", "navig tv install-adb")
    return Readiness("tv", True, "adb installed — local control", "")


class _Tv:
    """One connected TV; every adb error becomes a provider error."""

    def __init__(self, device: Any) -> None:
        self.adb = _adb()
        try:
            self.binary = self.adb.adb_path()
            answer = self.adb.connect(self.binary, str(device.address))
        except self.adb.TvError as exc:
            raise ProviderError(f"{device.id!r}: {exc}", exc.hint or DEBUGGING_HINT) from exc
        if answer.get("state") != "device":
            what = ("waits for you to accept this machine" if answer.get("state") == "unauthorized"
                    else "does not answer")
            raise ProviderError(f"{device.id!r} {what}", DEBUGGING_HINT)
        self.serial = answer["serial"]

    def do(self, name: str, *args: Any) -> Any:
        try:
            return getattr(self.adb, name)(self.binary, *args, serial=self.serial)
        except self.adb.TvError as exc:
            raise ProviderError(str(exc), exc.hint) from exc


def state(device: Any) -> dict[str, Any]:
    tv = _Tv(device)
    now = tv.do("state")
    power = "on" if now.get("awake") else "off"
    attributes: dict[str, Any] = {}
    if now.get("current_app"):
        attributes["app"] = _app_name(tv.adb, str(now["current_app"]).partition("/")[0])
    if now.get("model"):
        attributes["model"] = now["model"]
    volume = tv.do("volume")
    if volume is not None:
        attributes["volume"] = volume
    return {"power": power, "state": power, "online": True, "attributes": attributes}


def _app_name(adb: Any, package: str) -> str:
    return next((name for name, value in adb.APPS.items() if value == package), package)


def power(device: Any, on: bool) -> dict[str, Any]:
    _Tv(device).do("press", "wake" if on else "sleep")
    return {"provider": "tv", "device": device.address, "power": on}


def toggle(device: Any) -> dict[str, Any]:
    return power(device, state(device)["power"] != "on")


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    wrong = sorted(set(command) - {"power", "volume", "media", "app"})
    if wrong:
        raise ProviderError(f"a TV cannot set: {', '.join(wrong)}",
                            "supported: power, volume, media, app")
    if not command:
        raise ProviderError("nothing to set", "e.g. `navig home set <id> app=netflix`")
    tv = _Tv(device)
    if "power" in command:
        tv.do("press", "wake" if command["power"] else "sleep")
    if "app" in command:
        tv.do("press", "wake")
        tv.do("launch", str(command["app"]))
    if "volume" in command and tv.do("volume", float(command["volume"])) is None:
        raise ProviderError("this TV does not take a volume level",
                            "`navig tv volume up` and `navig tv volume down` still work")
    if "media" in command:
        tv.do("press", KEYS[str(command["media"])])
    return {"provider": "tv", "device": device.address, "sent": dict(command)}


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    raise ProviderError("a TV is not a vacuum", "point the command at the vacuum")
