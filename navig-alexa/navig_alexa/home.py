"""What a smart home needs from the Alexa account: say a command, set a volume, switch a
device Alexa controls, and sign in on Amazon's own page.

Built on the session in :mod:`navig_alexa.amp`. Every call opens the stored session, does
one thing and closes it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from navig_alexa import amp

_log = logging.getLogger(__name__)

SIGN_IN_PORT = 8791
SIGN_IN_MINUTES = 10
#: ``media`` words → the alexapy method that does it.
MEDIA = {"play": "play", "pause": "pause", "stop": "stop", "next": "next",
         "previous": "previous"}

#: Alexa understands the language its Echo is set to, so a vacuum command is said in it.
#: ``{name}`` is the name the device has in the Alexa app.
VACUUM_WORDS: dict[str, dict[str, str]] = {
    "en": {"start": "start {name}", "pause": "pause {name}", "stop": "stop {name}",
           "dock": "send {name} home", "locate": "find {name}"},
    "fr": {"start": "démarre {name}", "pause": "mets {name} en pause", "stop": "arrête {name}",
           "dock": "renvoie {name} à sa base", "locate": "trouve {name}"},
    "de": {"start": "starte {name}", "pause": "pausiere {name}", "stop": "stoppe {name}",
           "dock": "schicke {name} zur Ladestation", "locate": "finde {name}"},
    "es": {"start": "inicia {name}", "pause": "pausa {name}", "stop": "detén {name}",
           "dock": "manda {name} a su base", "locate": "encuentra {name}"},
    "it": {"start": "avvia {name}", "pause": "metti in pausa {name}", "stop": "ferma {name}",
           "dock": "manda {name} alla base", "locate": "trova {name}"},
}


@dataclass(frozen=True)
class Player:
    """What one Echo is doing now."""

    online: bool
    playing: bool = False
    volume: float | None = None
    title: str = ""


def run(action: Callable[[Any], Awaitable[Any]]) -> Any:
    """Open the stored session, await ``action(login)``, close it."""

    async def work() -> Any:
        login = await amp.open_session()
        try:
            return await action(login)
        finally:
            await amp.aclose(login)

    return asyncio.run(work())


async def _call(what: str, value: Any) -> Any:
    """Await one alexapy call; its errors become one honest sentence."""
    try:
        return await amp._maybe_await(value)
    except amp.AmpError:
        raise
    except Exception as exc:  # noqa: BLE001 - alexapy and aiohttp raise their own types
        raise amp.AmpError(f"Alexa did not {what}: {type(exc).__name__}",
                           amp.sanitize_error(exc)) from exc


async def _echo(login: Any, device: str) -> tuple[Any, amp.DeviceRow]:
    alexapy = amp.load_alexapy()
    raw = await _call("list your speakers", alexapy.AlexaAPI.get_devices(login))
    row = amp.resolve_targets(amp.normalize_echo_devices(raw), [device] if device else [])[0]
    locale = amp.locale_for_domain(str(getattr(login, "url", "") or ""))
    return alexapy.AlexaAPI(amp._TargetDevice(row, locale=locale), login), row


async def tell(login: Any, text: str, device: str = "") -> str:
    """Give Alexa a command in words, as if it was said to that Echo. Returns the Echo's name.

    Amazon accepts the words; it does not report what the command did."""
    words = " ".join(str(text or "").split())
    if not words:
        raise amp.AmpError("nothing to say to Alexa", 'e.g. navig alexa tell "start the vacuum"')
    if len(words) > amp.ANNOUNCE_MAX_CHARS:
        raise amp.AmpError(f"the command is longer than {amp.ANNOUNCE_MAX_CHARS} characters")
    api, row = await _echo(login, device)
    if not hasattr(api, "run_custom"):
        raise amp.AmpUnsupported("this alexapy cannot send text commands", amp.INSTALL_HINT)
    await _call("take the command", api.run_custom(words))
    return row.name


async def set_volume(login: Any, level: float, device: str = "") -> str:
    api, row = await _echo(login, device)
    await _call("change the volume",
                api.set_volume(min(max(float(level), 0.0), 1.0), queue_delay=0))
    return row.name


async def media(login: Any, action: str, device: str = "") -> str:
    if action not in MEDIA:
        raise amp.AmpError(f"an Echo cannot do {action!r}", "one of: " + ", ".join(MEDIA))
    api, row = await _echo(login, device)
    await _call(f"{action} the music", getattr(api, MEDIA[action])())
    return row.name


async def player(login: Any, device: str = "") -> Player:
    api, row = await _echo(login, device)
    if row.online is False:
        return Player(online=False)
    raw = await _call("report the player", api.get_state())
    info = raw.get("playerInfo") if isinstance(raw, dict) else None
    info = info if isinstance(info, dict) else {}
    volume = info.get("volume") if isinstance(info.get("volume"), dict) else {}
    text = info.get("infoText") if isinstance(info.get("infoText"), dict) else {}
    level = volume.get("volume")
    return Player(online=True, playing=str(info.get("state") or "").upper() == "PLAYING",
                  volume=round(level / 100, 2) if isinstance(level, (int, float)) else None,
                  title=str(text.get("title") or ""))


async def echo_mac(login: Any, row: amp.DeviceRow) -> str:
    """The Wi-Fi address of one Echo, or "" when Amazon does not give it."""
    api = amp.load_alexapy().AlexaAPI(amp._TargetDevice(row), login)
    getter = getattr(api, "get_wifi_details", None)
    if getter is None:
        return ""
    try:
        details = await amp._maybe_await(getter())
    except Exception as exc:  # noqa: BLE001 - only used to recognise a device already found
        _log.debug("no Wi-Fi details for an Echo: %s", type(exc).__name__)
        return ""
    return str(details.get("macAddress") or "") if isinstance(details, dict) else ""


async def switch(login: Any, entity_id: str, on: bool, brightness: int | None = None) -> None:
    """Switch a smart-home device that Alexa controls. Raises unless Amazon confirms it."""
    api = amp.load_alexapy().AlexaAPI
    if hasattr(api, "set_light_state_gql"):
        endpoints = await _call("list its devices", api.get_devices_gql(login)) or []
        if await _call("switch the device", api.set_light_state_gql(
                login, entity_id, on, endpoints=endpoints, brightness=brightness)):
            return
    answer = await _call("switch the device",
                         api.set_light_state(login, entity_id, on, brightness))
    responses = answer.get("controlResponses") if isinstance(answer, dict) else None
    if not responses or any(str(item.get("code", "")).upper() != "SUCCESS" for item in responses):
        raise amp.AmpError("Alexa could not switch that device",
                           "check in the Alexa app that it answers there")


def vacuum_words(action: str, name: str, domain: str) -> str:
    """The sentence that starts, pauses or docks ``name`` in the account's language."""
    language = amp.locale_for_domain(domain)[:2]
    template = VACUUM_WORDS.get(language, VACUUM_WORDS["en"]).get(action, "")
    return template.format(name=name)


# ── keeping the sign-in alive ────────────────────────────────────────────

VAULT_LABEL = "alexa/session"
_OAUTH_KEYS = ("access_token", "refresh_token", "expires_in", "mac_dms")


def _vault() -> Any:
    from navig_vault.core import get_vault  # noqa: PLC0415 - optional

    return get_vault()


def load_tokens() -> dict[str, Any]:
    """Amazon's refresh token from the vault: without it a sign-in lasts only as long as
    its cookies. {} when there is no vault or nothing stored."""
    try:
        secret = _vault().get_secret(VAULT_LABEL)
        data = json.loads(secret.reveal() if hasattr(secret, "reveal") else str(secret))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - absent, locked or empty: the cookies still work
        return {}


def save_tokens(login: Any) -> bool:
    """Keep the refresh token in the vault. False when there is none, or no vault."""
    data = {key: getattr(login, key, None) for key in _OAUTH_KEYS}
    if not data["refresh_token"]:
        return False
    data.update(email=str(getattr(login, "email", "") or ""), uuid=getattr(login, "uuid", None))
    try:
        # "value" is what the vault gives back: a bare record would lose all but one field.
        payload = json.dumps({"value": json.dumps(data)}).encode("utf-8")
        _vault().put(VAULT_LABEL, payload, provider="alexa")
    except Exception as exc:  # noqa: BLE001 - reported by the caller, never with the value
        _log.warning("the Alexa sign-in was not kept in the vault: %s", type(exc).__name__)
        return False
    return True


# ── signing in on Amazon's own page ──────────────────────────────────────


async def sign_in(email: str, domain: str, *, note: Callable[[str], None],
                  port: int = SIGN_IN_PORT, minutes: float = SIGN_IN_MINUTES) -> amp.LoginResult:
    """Open Amazon's real sign-in page through a small proxy on this machine, and keep the
    session it ends with. Password, captcha and two-step codes are all handled by Amazon's
    page; NAVIG stores none of them. The proxy listens on this machine only, and stops as
    soon as the sign-in is done."""
    alexapy = amp.load_alexapy()
    domain = amp.validate_domain(domain)
    email = email.strip()
    if not email:
        raise amp.AmpLoginFailed("an Amazon account email is required")
    try:
        from aiohttp import web  # noqa: PLC0415 - alexapy depends on both
        from alexapy.alexaproxy import AlexaProxy  # noqa: PLC0415
    except ImportError as exc:
        raise amp.AmpUnsupported("this alexapy has no sign-in page", amp.INSTALL_HINT) from exc
    amp.secure_session_dir()
    login = amp._create_login(alexapy, email=email, password="", domain=domain)
    proxy = AlexaProxy(login, f"http://127.0.0.1:{port}/")
    server = web.Application()
    server.router.add_route("*", "/{tail:.*}", proxy.all_handler)
    runner = web.AppRunner(server, access_log=None)
    try:
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", port).start()
        except OSError as exc:
            raise amp.AmpLoginFailed(f"port {port} is already in use",
                                     "pick another one with --port") from exc
        note(str(proxy.access_url()))
        for _ in range(int(minutes * 60)):
            if getattr(login, "authorization_code", None) or getattr(login, "access_token", None):
                break
            await asyncio.sleep(1)
        else:
            raise amp.AmpLoginFailed("nobody signed in", "run it again and open the link")
        if not await _call("accept the sign-in", login.test_loggedin()):
            raise amp.AmpLoginFailed(
                "Amazon did not accept the session",
                "check that the email is the one you signed in with, and the domain is yours")
        if not (login.status or {}).get("login_successful"):
            await _call("keep the session", login.finalize_login())
        return await _remember(login, email, domain, alexapy)
    finally:
        await runner.cleanup()
        await amp.aclose(login)


async def _remember(login: Any, email: str, domain: str, alexapy: Any) -> amp.LoginResult:
    amp.secure_session_dir()
    save_tokens(login)
    now = amp._now()
    state = amp.load_state()
    version = str(getattr(alexapy, "__version__", "") or amp.alexapy_version() or "")
    state.update(email=email, amazon_domain=domain, last_login_at=now, alexapy_version=version)
    error, inventory = "", amp.DeviceInventory()
    try:
        inventory = await amp.fetch_inventory(login, persist=False)
        amp._record_inventory(state, inventory, now)
    except amp.AmpError as exc:
        error = str(exc)
    amp.save_state(state)
    return amp.LoginResult(email=email, domain=domain, alexapy_version=version,
                           echo_count=len(inventory.echos),
                           smart_home_count=len(inventory.appliances), inventory_error=error)
