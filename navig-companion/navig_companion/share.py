"""Share what you are looking at with one of your contacts.

Contacts are local and tiny — ``~/.navig/companion/contacts.json``:

    {"yannick": {"name": "Yannick", "channels": {"telegram": "123456789"}}}

A *tag* is what you say out loud ("send this song to Yannick"). A tag may carry
several channels; Telegram is the one that can deliver files and links directly.
Instagram/Facebook have no personal-DM API without a Meta app review, so those
fall back to copying the link and opening the platform share page — the result
says exactly that instead of pretending a DM was sent.

Sources for "this":
* ``--song``     — the current YouTube Music track (`navig music now --json`)
* ``--file``     — an explicit path
* ``--clipboard-file`` — a file copied in Explorer (FileDropList)
* ``--url``      — an explicit link
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import time
import sys
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from navig.core.proc_text import console_encoding

HOME = Path.home() / ".navig" / "companion"
CONTACTS_PATH = HOME / "contacts.json"

CHANNEL_ORDER = ("telegram", "email", "instagram", "facebook", "clipboard")

INTENT_PATTERNS = (
    re.compile(r"(?i)\b(?:send|share)\s+(?:this|the|current|now)\s+(?P<kind>song|track|music|file|link|url)?\s*(?:to|with)\s+(?P<tag>[\w .-]+)"),
    re.compile(r"(?i)\b(?:envoie|partage)\s+(?:cette|cet|ce|la|le)?\s*(?P<kind>chanson|musique|fichier|lien)?\s*(?:à|a|avec)\s+(?P<tag>[\w .-]+)"),
    re.compile(r"(?i)\b(?:отправь|скинь|поделись)\s+(?:эту|это|текущую)?\s*(?P<kind>песню|трек|музыку|файл|ссылку)?\s*(?:для|к)\s+(?P<tag>[\w .-]+)"),
)
KIND_WORDS = {
    "song": "song", "track": "song", "music": "song",
    "chanson": "song", "musique": "song", "песню": "song", "трек": "song", "музыку": "song",
    "file": "file", "fichier": "file", "файл": "file",
    "link": "url", "url": "url", "lien": "url", "ссылку": "url",
}


@dataclass
class Payload:
    kind: str  # song | file | url | text
    title: str = ""
    artist: str = ""
    url: str = ""
    path: str = ""
    text_note: str = ""

    def caption(self) -> str:
        if self.kind == "file":
            return f"{Path(self.path).name}" + (f" — {self.text_note}" if self.text_note else "")
        if self.kind == "url":
            return self.url
        if self.kind == "text":
            return self.text_note
        line = self.title + (f" — {self.artist}" if self.artist else "")
        if self.text_note:
            line += f"\n{self.text_note}"
        return line


@dataclass
class SendResult:
    channel: str
    ok: bool
    detail: str


@dataclass
class Contact:
    tag: str
    name: str = ""
    channels: dict[str, str] = field(default_factory=dict)


def load_contacts() -> dict[str, Contact]:
    try:
        raw = json.loads(CONTACTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    contacts: dict[str, Contact] = {}
    if isinstance(raw, dict):
        for tag, value in raw.items():
            if isinstance(value, dict):
                channels = value.get("channels") if isinstance(value.get("channels"), dict) else {}
                contacts[str(tag).lower()] = Contact(
                    tag=str(tag).lower(),
                    name=str(value.get("name") or tag),
                    channels={str(k): str(v) for k, v in channels.items() if v},
                )
    return contacts


def save_contacts(contacts: dict[str, Contact]) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    doc = {
        tag: {"name": c.name or tag, "channels": c.channels}
        for tag, c in sorted(contacts.items())
    }
    tmp = CONTACTS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONTACTS_PATH)


def resolve(tag: str | None, contacts: dict[str, Contact] | None = None) -> Contact | None:
    contacts = contacts if contacts is not None else load_contacts()
    if not tag:
        return None
    key = tag.strip().lower().strip(" .,!?:;")
    if key in contacts:
        return contacts[key]
    for contact in contacts.values():
        if key == contact.name.lower() or key in contact.name.lower():
            return contact
    return None


def parse_intent(text: str) -> tuple[str, str | None]:
    """(kind, tag) from speech; kind defaults to 'song' when omitted."""
    cleaned = " ".join(text.split())
    for pattern in INTENT_PATTERNS:
        match = pattern.search(cleaned)
        if not match:
            continue
        tag = (match.group("tag") or "").strip(" .,!?:;")
        tag = re.split(r"\s+(?:on|via|through|par)\b", tag, maxsplit=1)[0].strip()
        word = (match.group("kind") or "").lower()
        return KIND_WORDS.get(word, "song"), tag or None
    return "song", None


def _track_from_doc(doc: Any) -> dict[str, Any] | None:
    if not isinstance(doc, dict):
        return None
    data = doc.get("data") if isinstance(doc.get("data"), dict) else doc
    for candidate in (data, data.get("now") if isinstance(data, dict) else None):
        if not isinstance(candidate, dict):
            continue
        track = candidate.get("track") if isinstance(candidate.get("track"), dict) else candidate
        if isinstance(track, dict) and track.get("title"):
            return track
    return None


def current_song() -> Payload | None:
    """The YouTube Music track, if the app is running; else the Windows media session."""
    try:
        out = subprocess.run(
            [sys.executable, "-m", "navig", "music", "now", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        track = _track_from_doc(json.loads(out.stdout)) if out.stdout.strip() else None
        if track:
            artists = track.get("artists") or track.get("artist") or []
            if isinstance(artists, str):
                artists = [artists]
            return Payload(
                kind="song",
                title=str(track.get("title") or ""),
                artist=", ".join(str(a) for a in artists if a),
                url=str(track.get("url") or ""),
            )
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    session = _windows_media_session()
    if session:
        return Payload(kind="song", title=session.get("title", ""), artist=session.get("artist", ""), url="")
    return None


def _windows_media_session() -> dict[str, str] | None:
    script = r"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
$null = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime]
$op = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()
$mgr = $asTask.MakeGenericMethod([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]).Invoke($null, @($op)).Result
if ($null -eq $mgr) { '{"ok":false}'; exit }
$session = $mgr.GetCurrentSession()
if ($null -eq $session) { '{"ok":false}'; exit }
$propsOp = $session.TryGetMediaPropertiesAsync()
$props = $asTask.MakeGenericMethod([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties]).Invoke($null, @($propsOp)).Result
[pscustomobject]@{ ok=$true; title=$props.Title; artist=$props.Artist; app=$session.SourceAppUserModelId } | ConvertTo-Json -Compress
"""
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Sta", "-Command", script],
            capture_output=True,
            text=True,
            encoding=console_encoding(),
            errors="replace",
            timeout=20,
        )
        doc = json.loads(out.stdout.strip().splitlines()[-1])
        if doc.get("ok") and doc.get("title"):
            return {"title": str(doc["title"]), "artist": str(doc.get("artist") or ""), "app": str(doc.get("app") or "")}
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        pass
    return None


def clipboard_file() -> str | None:
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", "Get-Clipboard -Format FileDropList | Select-Object -First 1 -ExpandProperty FullName"],
            capture_output=True,
            text=True,
            encoding=console_encoding(),
            errors="replace",
            timeout=15,
        )
        path = out.stdout.strip().splitlines()[0] if out.stdout.strip() else ""
        if path and Path(path).is_file():
            return path
    except (OSError, subprocess.SubprocessError, IndexError):
        pass
    return None


def _mtproto_logged_in() -> bool:
    try:
        from navig.telegram import config

        return bool(config.is_logged_in())
    except Exception:
        return False


def _send_mtproto(chat: str, *, text: str | None = None, path: str | None = None, caption: str = "") -> str:
    """Send as the operator's own Telegram account (MTProto/Telethon), not the bot."""
    from navig.telegram.media import resolve_entity
    from navig.telegram.user_client import UserClient

    async def run() -> None:
        async with UserClient() as client:
            entity = await resolve_entity(client, chat)
            if path:
                await client.send_file(entity, path, caption=caption)
            else:
                await client.send_message(entity, text or caption)

    asyncio.run(run())
    return f"sent from your Telegram account (MTProto) to {chat}"

def _telegram_token() -> str:
    try:
        from navig.config import get_config_manager

        token = get_config_manager().get_live("telegram.bot_token", None)
        if token:
            return str(token)
    except Exception:
        pass
    raise RuntimeError("Telegram bot token is not configured (telegram.bot_token)")


def _telegram_text(chat: str, text: str) -> str:
    from navig.telegram.api import telegram_send

    telegram_send(target=chat, message=text, parse_mode="", disable_notification=False)
    return f"sent via Telegram to chat {chat}"


def _telegram_file(chat: str, path: str, caption: str) -> str:
    import requests  # available in the NAVIG runtime

    token = _telegram_token()
    name = Path(path).name
    suffix = Path(path).suffix.lower()
    is_audio = suffix in (".mp3", ".m4a", ".ogg", ".oga", ".wav", ".flac")
    url = f"https://api.telegram.org/bot{token}/{'sendAudio' if is_audio else 'sendDocument'}"
    with open(path, "rb") as handle:
        field_name = "audio" if is_audio else "document"
        resp = requests.post(
            url,
            data={"chat_id": chat, "caption": caption[:1000]},
            files={field_name: (name, handle)},
            timeout=180,
        )
    if resp.status_code >= 400:
        detail = resp.text[:300]
        if resp.status_code == 403 and "initiate" in detail:
            raise RuntimeError(
                "Telegram won't let the bot message this person yet — they must "
                "open the bot and press Start (or be in a group with it), then retry."
            )
        raise RuntimeError(f"Telegram upload failed ({resp.status_code}): {detail}")
    return f"uploaded {name} to chat {chat}"


def _copy_and_open(text: str, share_url: str) -> str:
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", "Set-Clipboard -Value $args[0]", text],
            capture_output=True,
            text=True,
            encoding=console_encoding(),
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        webbrowser.open(share_url)
    except Exception:
        pass
    return "copied the link and opened the platform share page (no DM API)"


def deliver(contact: Contact, payload: Payload, *, channel: str | None = None, dry_run: bool = False) -> list[SendResult]:
    chosen = channel or next((c for c in CHANNEL_ORDER if c in contact.channels), None)
    if not chosen:
        return [SendResult("none", False, f"{contact.name} has no channels yet")]
    results: list[SendResult] = []

    if chosen == "telegram":
        chat = contact.channels.get("telegram", "")
        if not chat:
            return [SendResult("telegram", False, "no Telegram chat id for this contact")]
        if dry_run:
            return [SendResult("telegram", True, f"would send from your account to chat {chat}")]
        if not _mtproto_logged_in():
            return [
                SendResult(
                    "telegram",
                    False,
                    "MTProto user account is not logged in. Run `navig telegram login <phone>` "
                    "then `navig telegram confirm <code>`; the bot cannot message Yannick directly.",
                )
            ]
        try:
            caption = payload.caption()
            if payload.kind == "file":
                detail = _send_mtproto(chat, path=payload.path, caption=caption)
            else:
                if payload.url and payload.kind == "song":
                    caption = f"🎵 {caption}\n{payload.url}"
                detail = _send_mtproto(chat, text=caption)
            results.append(SendResult("telegram", True, detail))
        except Exception as exc:  # noqa: BLE001
            results.append(SendResult("telegram", False, str(exc)))
        return results

    if chosen in ("instagram", "facebook"):
        handle = contact.channels.get(chosen, "")
        target = payload.url or (f"https://www.youtube.com/results?search_query={payload.title.replace(' ', '+')}" if payload.title else "")
        if not target:
            return [SendResult(chosen, False, "nothing to link to (share a URL or a song with a link)")]
        if dry_run:
            return [SendResult(chosen, True, f"would open a share page for @{handle}")]
        share = (
            f"https://www.facebook.com/sharer/sharer.php?u={target}"
            if chosen == "facebook"
            else "https://www.instagram.com/direct/new/"
        )
        return [SendResult(chosen, True, _copy_and_open(target, share))]

    if chosen == "clipboard":
        if dry_run:
            return [SendResult("clipboard", True, "would copy")]
        text = payload.url or payload.caption()
        try:
            subprocess.run(["powershell.exe", "-NoProfile", "-Command", "Set-Clipboard -Value $args[0]", text], capture_output=True, timeout=15)
            return [SendResult("clipboard", True, "copied to clipboard")]
        except Exception as exc:  # noqa: BLE001
            return [SendResult("clipboard", False, str(exc))]

    return [SendResult(chosen, False, f"{chosen} delivery is not implemented yet")]


def spoken_summary(contact: Contact, payload: Payload, results: list[SendResult]) -> str:
    ok = [r for r in results if r.ok]
    if not ok:
        reason = results[0].detail if results else "no channel"
        return f"I couldn't send it to {contact.name}: {reason}"
    what = payload.title + (f" by {payload.artist}" if payload.artist else "") if payload.kind == "song" else Path(payload.path).name if payload.kind == "file" else "the link"
    channels = ", ".join(r.channel for r in ok)
    return f"Sent {what} to {contact.name} via {channels}."


__all__ = [
    "Contact", "Payload", "SendResult", "load_contacts", "save_contacts", "resolve",
    "parse_intent", "current_song", "clipboard_file", "deliver", "spoken_summary",
]

#: Fallback voices when the operator has no OBS voice for a language.
FALLBACK_VOICES = {
    "fr": ("edge", "fr-FR-HenriNeural"),
    "en": ("edge", "en-US-GuyNeural"),
    "ru": ("edge", "ru-RU-DmitryNeural"),
}


def default_voice(lang: str) -> tuple[str, str]:
    """The operator's OBS voice for a language, else a clear Edge neural voice."""
    try:
        from navig.config import get_config_manager

        raw = get_config_manager().get_live("obs.show.say_voices", None)
        if isinstance(raw, str):
            raw = json.loads(raw)
        if isinstance(raw, dict):
            entry = raw.get(lang) if isinstance(raw.get(lang), dict) else None
            if entry and entry.get("provider") and entry.get("voice"):
                return str(entry["provider"]), str(entry["voice"])
    except Exception:
        pass
    return FALLBACK_VOICES.get(lang, FALLBACK_VOICES["en"])


def synthesize_voice(
    text: str,
    *,
    provider: str | None = None,
    voice: str | None = None,
    lang: str = "fr",
    style: str | None = None,
    output: str | None = None,
) -> str:
    """Render ``text`` to an audio file with the dock/OBS TTS. Returns the path."""
    if not text.strip():
        raise ValueError("nothing to say")
    provider = provider or default_voice(lang)[0]
    voice = voice or default_voice(lang)[1]
    out_dir = HOME / "voice-notes"
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = ".mp3"
    path = Path(output) if output else out_dir / f"note-{int(time.time())}{suffix}"
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "navig",
        "voice",
        "speak",
        text,
        "--lang",
        lang,
        "--provider",
        provider,
        "--voice",
        voice,
        "--output",
        str(path),
        "--no-play",
    ]
    if style:
        cmd += ["--style", style]
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    if out.returncode != 0 or not path.is_file():
        detail = (out.stderr or out.stdout).strip()[:500]
        raise RuntimeError(f"TTS failed: {detail or 'no audio produced'}")
    return str(path)


