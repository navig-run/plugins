"""Telegram stories from a user account — the one surface the bot API cannot reach.

A story is posted as a PERSON (or a channel that person administers), so it goes through
the MTProto user session, never the bot. :func:`plan_story` checks the file and the options
without touching the network — the CLI shows that plan and sends nothing unless asked —
and :func:`send_story` makes the one ``stories.sendStory`` call.

Limits that are the platform's, not ours: a video story is at most 60 seconds; a story
lives 6, 12, 24 or 48 hours (anything but 24 needs Premium — the server refuses it, and
the error is passed through as it came); the caption is short (1024 characters with
Premium, 200 without — not checked here for the same reason).
"""

from __future__ import annotations

import json
import random
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

VIDEO_EXT = (".mp4", ".mov", ".m4v")
PHOTO_EXT = (".jpg", ".jpeg", ".png")
PERIODS_H = (6, 12, 24, 48)
PRIVACY = ("public", "contacts", "close-friends")
MAX_VIDEO_S = 60.0


class StoryError(ValueError):
    """The story cannot be posted as asked; the message says why."""


@dataclass
class StoryPlan:
    path: str
    kind: str                 # "video" | "photo"
    peer: str
    period_h: int
    privacy: str
    caption: str
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _probe(path: Path) -> tuple[float | None, int | None, int | None]:
    exe = shutil.which("ffprobe")
    if not exe:
        return None, None, None
    out = subprocess.run([exe, "-v", "error", "-select_streams", "v:0", "-show_entries",  # noqa: S603
                          "stream=width,height:format=duration", "-of", "json", str(path)],
                         capture_output=True, text=True, encoding="utf-8", errors="replace",
                         timeout=60, check=False)
    try:
        d = json.loads(out.stdout or "{}")
        s = (d.get("streams") or [{}])[0]
        return float(d["format"]["duration"]), int(s["width"]), int(s["height"])
    except (KeyError, ValueError, TypeError, IndexError):
        return None, None, None


def plan_story(path: str | Path, *, caption: str = "", peer: str = "me", period_h: int = 24,
               privacy: str = "public") -> StoryPlan:
    """Check one story before anything is sent. Raises :class:`StoryError` on a refusal."""
    p = Path(path)
    if not p.is_file():
        raise StoryError(f"no such file: {p}")
    ext = p.suffix.lower()
    if ext in VIDEO_EXT:
        kind = "video"
    elif ext in PHOTO_EXT:
        kind = "photo"
    else:
        raise StoryError(f"a story is a video ({', '.join(VIDEO_EXT)}) or a photo ({', '.join(PHOTO_EXT)})")
    if period_h not in PERIODS_H:
        raise StoryError(f"period is one of {', '.join(map(str, PERIODS_H))} hours")
    if privacy not in PRIVACY:
        raise StoryError(f"privacy is one of {', '.join(PRIVACY)}")
    plan = StoryPlan(str(p), kind, peer or "me", period_h, privacy, caption or "")
    if kind == "video":
        plan.duration, plan.width, plan.height = _probe(p)
        if plan.duration is None:
            plan.notes.append("could not read the video (ffprobe missing?) — length not checked")
        elif plan.duration > MAX_VIDEO_S + 0.05:
            raise StoryError(f"a video story is at most {MAX_VIDEO_S:g} s — this one is {plan.duration:.1f} s")
        if plan.width and plan.height and plan.width > plan.height:
            plan.notes.append("the video is wider than tall — a story frame is vertical")
    if period_h != 24:
        plan.notes.append(f"{period_h} h stories need Telegram Premium on the posting account")
    return plan


def _privacy_rules(name: str) -> list[Any]:
    from telethon.tl import types

    return {
        "public": [types.InputPrivacyValueAllowAll()],
        "contacts": [types.InputPrivacyValueAllowContacts()],
        "close-friends": [types.InputPrivacyValueAllowCloseFriends()],
    }[name]


async def send_story(client, plan: StoryPlan) -> dict[str, Any]:
    """Upload the file and post it as a story. Returns ``{id, peer}``."""
    from telethon.tl import types
    from telethon.tl.functions.stories import SendStoryRequest

    uploaded = await client.upload_file(plan.path)
    if plan.kind == "video":
        media = types.InputMediaUploadedDocument(
            file=uploaded, mime_type="video/mp4",
            attributes=[types.DocumentAttributeVideo(duration=float(plan.duration or 0), w=int(plan.width or 720),
                                                     h=int(plan.height or 1280), supports_streaming=True)])
    else:
        media = types.InputMediaUploadedPhoto(file=uploaded)
    peer = await client.get_input_entity(plan.peer)
    result = await client(SendStoryRequest(
        peer=peer, media=media, privacy_rules=_privacy_rules(plan.privacy), caption=plan.caption or None,
        period=plan.period_h * 3600, random_id=random.randrange(1, 2**63)))
    story_id = None
    for upd in getattr(result, "updates", None) or []:
        story = getattr(upd, "story", None)
        if story is not None and getattr(story, "id", None):
            story_id = story.id
            break
        if getattr(upd, "id", None) and type(upd).__name__ == "UpdateStoryID":
            story_id = upd.id
            break
    return {"id": story_id, "peer": plan.peer}
