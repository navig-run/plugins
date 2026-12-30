"""Alexa — Echo speakers, and any device only Alexa can reach.

Built on ``navig-alexa``, which keeps the owner's Amazon session. Two sorts of device:

* an **Echo** (``dev_id`` is its serial): volume, music, and speaking;
* a **device Alexa controls** (``entity_id`` is its Alexa id): on, off and brightness go
  through Alexa's own switch, a vacuum's start and dock are said in words.

Amazon has no public interface for this: NAVIG does what the Alexa app does, so Amazon can
break it. For a device known only through Alexa, NAVIG cannot read the state, and says so.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from navig_home.errors import NotConfigured
from navig_home.providers import base
from navig_home.providers.base import ProviderError, Readiness

INSTALL_HINT = 'pip install "navig-home[alexa]"'
CONNECT_HINT = "sign in: navig home connect alexa"


def _home() -> Any:
    if not (base.installed("navig_alexa") and base.installed("alexapy")):
        raise NotConfigured("the Alexa connector is not installed", INSTALL_HINT)
    from navig_alexa import home  # noqa: PLC0415 - optional

    return home


def signed_in() -> bool:
    if not base.installed("navig_alexa"):
        return False
    from navig_alexa import amp  # noqa: PLC0415 - optional

    return amp.stored_session() is not None


def ready() -> Readiness:
    try:
        _home()
    except NotConfigured as exc:
        return Readiness("alexa", False, str(exc), exc.hint)
    if not signed_in():
        return Readiness("alexa", False, "nobody is signed in to Amazon", CONNECT_HINT)
    return Readiness("alexa", True, "signed in to Amazon", "")


def _run(action: Callable[[Any, Any], Awaitable[Any]]) -> Any:
    """``action(home, login)`` in the stored session; Alexa's errors become ours."""
    home = _home()
    from navig_alexa.amp import AmpError, AmpLoginRequired  # noqa: PLC0415 - optional

    try:
        return home.run(lambda login: action(home, login))
    except AmpLoginRequired as exc:
        raise NotConfigured(str(exc), CONNECT_HINT) from exc
    except AmpError as exc:
        raise ProviderError(str(exc), exc.hint) from exc


def is_echo(device: Any) -> bool:
    return bool(getattr(device, "dev_id", ""))


def _sent(device: Any, **what: Any) -> dict[str, Any]:
    return {"provider": "alexa", "device": getattr(device, "id", ""), **what}


def state(device: Any) -> dict[str, Any]:
    if not is_echo(device):
        return {"power": "unknown", "state": "unknown", "online": None,
                "attributes": {"note": "controlled through Alexa, which does not report its state"}}
    now = _run(lambda home, login: home.player(login, device.dev_id))
    attributes: dict[str, Any] = {"playing": now.playing}
    if now.volume is not None:
        attributes["volume"] = now.volume
    if now.title:
        attributes["title"] = now.title
    word = "playing" if now.playing else "idle"
    return {"power": "on" if now.online else "unknown", "state": word if now.online else "offline",
            "online": now.online, "attributes": attributes}


def power(device: Any, on: bool) -> dict[str, Any]:
    if is_echo(device):
        raise ProviderError("an Echo cannot be switched on or off",
                            "stop its music with `navig home set <id> media=stop`")
    if (getattr(device, "actions", {}) or {}).get("start"):  # a vacuum: say it in words
        return vacuum_action(device, "start" if on else "dock")
    _run(lambda home, login: home.switch(login, device.entity_id, on))
    return _sent(device, power=on)


def toggle(device: Any) -> dict[str, Any]:
    raise ProviderError("NAVIG cannot read this device's state through Alexa",
                        "use `navig home on <id>` or `navig home off <id>`")


def apply(device: Any, command: dict[str, Any]) -> dict[str, Any]:
    allowed = {"volume", "media"} if is_echo(device) else {"power", "brightness"}
    wrong = sorted(set(command) - allowed)
    if wrong:
        raise ProviderError(f"through Alexa this device cannot set: {', '.join(wrong)}",
                            f"supported: {', '.join(sorted(allowed))}")
    if not command:
        raise ProviderError("nothing to set", "e.g. `navig home set <id> volume=0.3`")

    async def work(home: Any, login: Any) -> None:
        if "volume" in command:
            await home.set_volume(login, float(command["volume"]), device.dev_id)
        if "media" in command:
            await home.media(login, str(command["media"]), device.dev_id)
        if "power" in command or "brightness" in command:
            await home.switch(login, device.entity_id, bool(command.get("power", True)),
                              command.get("brightness"))

    _run(work)
    return _sent(device, sent=dict(command))


def vacuum_action(device: Any, action: str) -> dict[str, Any]:
    words = (getattr(device, "actions", {}) or {}).get(action, "")
    if not words:
        known = ", ".join(sorted(getattr(device, "actions", {}) or {})) or "none"
        raise ProviderError(f"no words are set for {action!r} on {getattr(device, 'id', '?')!r}",
                            f"it knows: {known}")
    echo = _run(lambda home, login: home.tell(login, words))
    return _sent(device, action=action, said=words, to=echo,
                 note="Alexa took the command; it does not report what the vacuum did")


def speak(text: str, serials: list[str]) -> dict[str, str]:
    """Say one line on these Echos. Returns ``{serial: ""}`` for each that spoke, or
    its error: one silent speaker does not stop the others."""

    async def work(_home: Any, login: Any) -> dict[str, str]:
        from navig_alexa import amp  # noqa: PLC0415 - optional

        everything = await amp.fetch_inventory(login)
        answers = {}
        for serial in serials:
            try:
                result = await amp.announce(login, message=text, devices=[serial],
                                            method="tts", inventory=everything)
                answers[serial] = next((row.error for row in result.rows if not row.ok), "")
            except amp.AmpError as exc:
                answers[serial] = str(exc)
        return answers

    return _run(work)


_APPLIANCE_KINDS = (("VACUUM", "vacuum"), ("LIGHT", "light"), ("PLUG", "switch"),
                    ("SWITCH", "switch"), ("THERMOSTAT", "climate"), ("FAN", "switch"))


def account_devices() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(echos, other devices Alexa controls)`` in the inventory's words."""

    async def work(home: Any, login: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        from navig_alexa import amp  # noqa: PLC0415 - optional

        everything = await amp.fetch_inventory(login)
        echos = [{"dev_id": row.identifier, "name": row.name, "model": row.device_type,
                  "kind": "media", "mac": await home.echo_mac(login, row)}
                 for row in everything.echos if row.identifier and _speaks(row)]
        domain = str(getattr(login, "url", "") or "")
        others = []
        for row in everything.appliances:
            kind = next((kind for word, kind in _APPLIANCE_KINDS
                         if word in row.device_type.upper()), "other")
            item: dict[str, Any] = {"entity_id": row.identifier, "name": row.name, "kind": kind,
                                    "model": row.detail}
            if kind == "vacuum":
                said = {word: home.vacuum_words(word, row.name, domain)
                        for word in ("start", "pause", "stop", "dock", "locate")}
                item["actions"] = {word: text for word, text in said.items() if text}
            others.append(item)
        return echos, others

    return _run(work)


def _speaks(row: Any) -> bool:
    """A real speaker, not the Alexa app on a phone or a Fire TV (NAVIG drives that itself)."""
    return row.family.upper() in ("ECHO", "KNIGHT", "ROOK", "")
