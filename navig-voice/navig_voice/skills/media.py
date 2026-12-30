"""The ``media`` skill: music, approved radio stations and the owner's own files.

Three sources, tried in this order, and the answer always names where the sound comes from:

1. a radio station the owner put in ``plugins.voice.media.radio`` — played on the speaker;
2. a file under ``plugins.voice.media.library`` — played on the speaker;
3. ``navig music`` — the owner's own YouTube Music app, on the computer it runs on.

A voice can never supply an address: only stations the owner approved are opened.
"""

from __future__ import annotations

from typing import Any

from navig_voice import plans
from navig_voice.home import failure_detail, json_payload, one_line
from navig_voice.nlu import Parsed
from navig_voice.skills.base import Reply, SkillContext, SkillManifest, SlotSpec, VoiceSkill

TIMEOUT = 45.0


class MediaSkill(VoiceSkill):
    """Play, pause, resume, skip, stop, set the volume, say what plays."""

    manifest = SkillManifest(
        name="media",
        description=(
            "Play music, a playlist, an approved radio station or a local file; pause, resume, "
            "skip, stop, set the volume and say what is playing and where."
        ),
        accepted_intents=("media.play", "media.pause", "media.resume", "media.next", "media.previous",
                          "media.stop", "media.volume", "media.status"),
        data_sources=("navig music",),
        handler="navig_voice.skills.media:MediaSkill",
        requires_commit=("media.play", "media.pause", "media.resume", "media.next", "media.previous",
                         "media.stop", "media.volume"),
        slots=(SlotSpec("query", "text"), SlotSpec("type", "enum"), SlotSpec("level", "number")),
    )

    def _reply(self, ctx: SkillContext, intent: str, key: str, *, ok: bool = True,
               data: dict[str, Any] | None = None, **values: Any) -> Reply:
        text = ctx.t(key, **values)
        return Reply(speech=text, display_text=text, ok=ok, intent=intent, skill=self.name,
                     language=ctx.language_code, data=data or {})

    def handle(self, parsed: Parsed, ctx: SkillContext) -> Reply:
        if ctx.player is not None and ctx.player.title:
            return self._reply(ctx, parsed.intent, "media_now", title=ctx.player.title,
                               output=ctx.t("this_speaker"))
        ok, body, reason = self._music(ctx, "now")
        title = _title(body)
        if not ok:
            return self._reply(ctx, parsed.intent, "media_failed", ok=False, reason=reason)
        if not title or not (body.get("state") or {}).get("playing"):
            return self._reply(ctx, parsed.intent, "media_nothing")
        return self._reply(ctx, parsed.intent, "media_now", title=title, output="YouTube Music")

    def propose(self, parsed: Parsed, ctx: SkillContext) -> plans.Proposal | None:
        if parsed.intent == "media.status":
            return None
        return plans.Proposal(
            skill=self.name, intent=parsed.intent, language=ctx.language_code,
            speech=ctx.t("media_plan"), data={"action": parsed.intent.partition(".")[2], **dict(parsed.slots)},
        )

    def commit(self, proposal: plans.Proposal, ctx: SkillContext) -> Reply:
        action, data = proposal.data["action"], dict(proposal.data)
        if action == "volume" and data.get("delta"):
            data["level"], reason = self._louder(ctx, int(data["delta"]))
            if data["level"] is None:
                return self._reply(ctx, proposal.intent, "media_failed", ok=False, reason=reason)
        if action == "play" and (data.get("query") or data.get("type") == "radio"):
            return self._play(str(data.get("query") or ""), str(data.get("type") or ""), ctx, proposal.intent)
        player = ctx.player
        if player is not None and player.title and action in ("pause", "resume", "play", "stop", "volume"):
            {"pause": player.pause, "resume": player.resume, "play": player.resume, "stop": player.stop,
             "volume": lambda: player.set_volume(int(data.get("level") or 0) / 100)}[action]()
            return self._reply(ctx, proposal.intent, f"media_done_{action}", output=ctx.t("this_speaker"),
                               level=data.get("level"))
        if action in ("resume", "play"):
            # `navig music` can only toggle: look first, so "resume" never pauses.
            ok, body, reason = self._music(ctx, "now")
            if ok and not (body.get("state") or {}).get("playing"):
                ok, body, reason = self._music(ctx, "toggle")
        else:
            args = {"pause": ["pause"], "stop": ["pause"], "next": ["next"], "previous": ["previous"],
                    "volume": ["volume", str(data.get("level"))]}[action]
            ok, body, reason = self._music(ctx, *args)
        if not ok:
            return self._reply(ctx, proposal.intent, "media_failed", ok=False, reason=reason)
        return self._reply(ctx, proposal.intent, f"media_done_{action}", output="YouTube Music",
                           level=data.get("level"))

    def pause_music(self, ctx: SkillContext) -> None:
        """Quiet the music app if it plays. Nothing to stop is not a failure."""
        ok, body, _reason = self._music(ctx, "now")
        if ok and (body.get("state") or {}).get("playing"):
            self._music(ctx, "pause")

    def _louder(self, ctx: SkillContext, delta: int) -> tuple[int | None, str]:
        """The level "louder" means, from what is playing now."""
        if ctx.player is not None and ctx.player.title:
            now: Any = ctx.player.volume
        else:
            ok, body, reason = self._music(ctx, "volume")
            now = body.get("volume")
            if not ok or not isinstance(now, (int, float)):
                return None, reason or "the volume could not be read"
        return max(0, min(100, int(now) + delta)), ""

    def _play(self, query: str, kind: str, ctx: SkillContext, intent: str) -> Reply:
        stations = dict(getattr(ctx.config, "radio", {}) or {})
        station = _best(query, stations) if stations else ""
        if kind == "radio" and not station:
            names = ", ".join(stations) or ctx.t("media_no_stations")
            return self._reply(ctx, intent, "media_unknown_station", ok=False, options=names,
                               data={"stations": list(stations)})
        if station:
            return self._on_speaker(ctx, intent, station, lambda: ctx.player.play_radio(station, stations[station]))
        if ctx.player is not None and query:
            path = ctx.player.find_file(query)
            if path is not None:
                return self._on_speaker(ctx, intent, path.stem, lambda: ctx.player.play_file(path))
        ok, body, reason = self._music(ctx, "play", "--type", kind if kind in ("playlist", "album") else "auto",
                                       "--", query)
        if not ok:
            return self._reply(ctx, intent, "media_failed", ok=False, reason=reason)
        return self._reply(ctx, intent, "media_playing", title=_title(body) or query, output="YouTube Music",
                           data={"output": "YouTube Music"})

    def _on_speaker(self, ctx: SkillContext, intent: str, title: str, start: Any) -> Reply:
        if ctx.player is None:
            return self._reply(ctx, intent, "media_needs_speaker", ok=False)
        problem = start()
        if problem:
            return self._reply(ctx, intent, "media_failed", ok=False, reason=problem)
        return self._reply(ctx, intent, "media_playing", title=title, output=ctx.t("this_speaker"),
                           data={"output": "speaker"})

    def _music(self, ctx: SkillContext, *args: str) -> tuple[bool, dict[str, Any], str]:
        # Options go before `--`, so a spoken title can never be read as one.
        result = ctx.runner([ctx.config.navig_bin, "music", args[0], "--json", *args[1:]], TIMEOUT, None)
        body = json_payload(result)
        body = body if isinstance(body, dict) else {}
        if result.ok and body.get("ok", True):
            return True, body.get("data") if isinstance(body.get("data"), dict) else {}, ""
        error = body.get("error")
        reason = str(error.get("message") or "") if isinstance(error, dict) else ""
        return False, {}, one_line(reason or failure_detail(result, "navig music"))


def _title(body: dict[str, Any]) -> str:
    track = body.get("track") if isinstance(body.get("track"), dict) else {}
    artists = track.get("artists") or []
    title = str(track.get("title") or "")
    return f"{title} — {', '.join(map(str, artists))}" if title and artists else title


def _best(query: str, names: Any) -> str:
    """The one name the words point at; an unclear request is no match."""
    from navig_voice.nlu import fold  # noqa: PLC0415

    wanted = " ".join(fold(query).split())
    if not wanted:
        return next(iter(names)) if len(names) == 1 else ""
    exact = [n for n in names if fold(n) == wanted]
    near = exact or [n for n in names if wanted in fold(n) or fold(n) in wanted]
    return near[0] if len(near) == 1 else ""


__all__ = ["MediaSkill"]
