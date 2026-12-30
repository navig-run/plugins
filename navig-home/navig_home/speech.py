"""Speech — make the house talk, through the best channel that exists.

Honest channels, in preference order:

1. **Echo speakers** — through the Amazon account connected with ``navig home connect alexa``.
2. **Home Assistant TTS** — ``tts.speak`` onto a media player, for a home that has one.
3. **Telegram** — when no speaker is reachable, the same sentence becomes a message on the
   operator's phone. The bot token is never printed, logged, or included in an error.

Speakers follow the inventory's ``room``: ``--room office`` speaks only there. If no channel
exists, the command fails with the exact setup (exit non-zero, never a silent no-op). ``--dry-run`` shows the routing decision without sending anything.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from navig_home.errors import HomeError, NotConfigured, UsageError
from navig_home.inventory import Device, resolve
from navig_home.providers import alexa, base, ha

TELEGRAM_HINT = (
    "set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (or navig config telegram.bot_token/"
    "telegram.chat_id) to have the house message you when no speaker is reachable"
)
HA_TTS_HINT = (
    "point NAVIG at a Home Assistant TTS entity: navig config set homeassistant.tts_entity "
    "tts.google_translate_en_com — then media_player entities can speak"
)
MAX_TEXT = 500


@dataclass
class Channel:
    name: str
    ready: bool
    detail: str = ""
    hint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"channel": self.name, "ready": self.ready, "detail": self.detail,
                "hint": self.hint}


def _media_devices(devices: list[Device]) -> list[Device]:
    return [
        device for device in devices
        if device.kind == "media" and device.provider == "ha" and device.entity_id
    ]


def _echos(devices: list[Device]) -> list[Device]:
    return [device for device in devices if device.provider == "alexa" and device.dev_id]


def _speakers(devices: list[Device]) -> list[Device]:
    return _echos(devices) + _media_devices(devices)


def channels(devices: list[Device] | None = None) -> list[Channel]:
    devices = devices or []
    players = _media_devices(devices)
    url, token = base.ha_target()
    ha_configured = bool(url and token)
    tts = base.tts_entity()
    notify = base.notify_service()
    tg_token, tg_chat = base.telegram_target()
    if not ha_configured:
        ha_detail = "Home Assistant is not configured"
    elif tts and players:
        ha_detail = f"{len(players)} media player(s) · tts {tts}"
    elif tts:
        ha_detail = "tts configured, but no media_player in the inventory"
    else:
        ha_detail = "no TTS entity configured"
    echos = _echos(devices)
    signed_in = bool(echos) and alexa.signed_in()
    return [
        Channel("alexa", signed_in,
                f"{len(echos)} Echo speaker(s)" if signed_in
                else "Echo speakers known, but nobody is signed in to Amazon" if echos
                else "no Echo speaker in the inventory", alexa.CONNECT_HINT),
        Channel("ha-tts", bool(ha_configured and tts and players), ha_detail, HA_TTS_HINT),
        Channel("ha-notify", bool(ha_configured and notify),
                f"notify.{notify}" if notify else "no notify service configured",
                "navig config set homeassistant.notify_service notify.<your_service>"),
        Channel("telegram", bool(tg_token and tg_chat),
                "bot + chat configured" if tg_token and tg_chat else "not configured",
                TELEGRAM_HINT),
    ]


def _targets(devices: list[Device], *, room: str, device_id: str) -> list[Device]:
    if device_id:
        device = resolve(device_id, devices)
        if device not in _speakers(devices):
            raise UsageError(
                f"{device.id!r} is not a speaker NAVIG can talk through",
                "pick an Echo, or a Home Assistant media player "
                "(entity_id media_player.<room>)",
            )
        return [device]
    players = _speakers(devices)
    if room:
        wanted = room.strip().lower()
        players = [device for device in players if device.room.strip().lower() == wanted]
        if not players:
            rooms = sorted({device.room for device in _speakers(devices) if device.room})
            raise UsageError(
                f"no speaker is in room {room!r}",
                "rooms with speakers: " + (", ".join(rooms) or "none")
                + " — `navig home list --kind media`",
            )
    return players


def _check_text(text: str) -> str:
    message = str(text or "").strip()
    if not message:
        raise UsageError("nothing to say", 'pass the words: navig home speak "dinner is ready"')
    if len(message) > MAX_TEXT:
        raise UsageError(f"the line is {len(message)} characters (limit {MAX_TEXT})",
                         "keep spoken announcements short")
    return message


def send_telegram(token: str, chat_id: str, text: str) -> dict[str, Any]:
    base.http_json(
        f"https://api.telegram.org/bot{token}/sendMessage",
        method="POST",
        body={"chat_id": chat_id, "text": text, "disable_notification": False},
        service="Telegram",
        hint="check the bot token and chat id; the bot must have started a chat with you",
        expose_url=False,
    )
    return {"channel": "telegram", "detail": "sent to the configured chat"}


def speak(
    text: str,
    *,
    devices: list[Device],
    room: str = "",
    device_id: str = "",
    dry_run: bool = False,
    tts: str = "",
    alexa_sender: Callable[[str, list[str]], dict[str, str]] | None = None,
    ha_sender: Callable[[str, str, str], dict[str, Any]] | None = None,
    telegram_sender: Callable[[str, str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Say one line through the first working channel; return what was delivered where."""
    message = _check_text(text)
    players = _targets(devices, room=room, device_id=device_id)
    tts_entity = tts or base.tts_entity()
    notify = base.notify_service()
    ha_url, ha_token = base.ha_target()
    tg_token, tg_chat = base.telegram_target()
    plan: list[dict[str, Any]] = []

    echos = _echos(players)
    players = [player for player in players if player not in echos]
    for echo in echos:
        plan.append({"channel": "alexa", "target": echo.dev_id, "room": echo.room,
                     "detail": echo.name})
    if players and tts_entity:
        for player in players:
            plan.append({
                "channel": "ha-tts",
                "target": player.entity_id,
                "room": player.room,
                "detail": f"{tts_entity} → {player.entity_id}",
            })
    if plan:
        pass
    elif notify and ha_url and ha_token:
        plan.append({
            "channel": "ha-notify",
            "target": f"notify.{notify}",
            "room": room,
            "detail": "notification instead of speech (no TTS entity configured)",
        })
    elif tg_token and tg_chat:
        plan.append({"channel": "telegram", "target": "configured chat", "room": room,
                     "detail": message})
    if not plan:
        raise NotConfigured(
            "nothing in this home can speak yet",
            f"Echo speakers: {alexa.CONNECT_HINT} · Home Assistant TTS: {HA_TTS_HINT} · Telegram: {TELEGRAM_HINT}",
        )

    delivered: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if dry_run:
        return {"ok": True, "dry_run": True, "text": message, "delivered": [],
                "would": plan, "skipped": skipped}

    sender = ha_sender or ha.speak
    alexa_hint = ""
    telegram = telegram_sender or send_telegram
    said: dict[str, str] = {}
    if echos:
        try:  # one sign-in for all of them
            said = (alexa_sender or alexa.speak)(message, [echo.dev_id for echo in echos])
        except HomeError as exc:
            said = {echo.dev_id: str(exc) for echo in echos}
            alexa_hint = exc.hint
    for entry in plan:
        if entry["channel"] == "alexa":
            error = said.get(str(entry["target"]), "Alexa did not answer for this speaker")
            if error:
                skipped.append({**entry, "error": error, "hint": alexa_hint})
            else:
                delivered.append(entry)
            continue
        if entry["channel"] == "ha-tts":
            try:
                sender(message, str(entry["target"]), tts_entity)
            except Exception as exc:  # noqa: BLE001 - report per-target, keep trying others
                skipped.append({**entry, "error": str(exc),
                                "hint": getattr(exc, "hint", "")})
                continue
            delivered.append(entry)
        elif entry["channel"] == "ha-notify":
            try:
                ha.call_service("notify", notify, {"message": message})
            except Exception as exc:  # noqa: BLE001 - fall through to Telegram
                skipped.append({**entry, "error": str(exc),
                                "hint": getattr(exc, "hint", "")})
                continue
            delivered.append(entry)
        else:
            try:
                telegram(tg_token, tg_chat, message)
            except Exception as exc:  # noqa: BLE001 - reported, not raised, so --json is honest
                skipped.append({**entry, "error": str(exc),
                                "hint": getattr(exc, "hint", "")})
                continue
            delivered.append(entry)

    if not delivered:
        first = skipped[0] if skipped else {}
        raise NotConfigured(
            f"could not speak: {first.get('error') or 'no channel delivered'}",
            str(first.get("hint") or "check the speech channels with `navig home providers`"),
        )
    return {"ok": True, "dry_run": False, "text": message, "delivered": delivered,
            "skipped": skipped}
