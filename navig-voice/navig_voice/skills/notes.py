"""The ``notes`` skill: dictate a note, once, into NAVIG's own inbox.

``navig inbox capture`` is the only writer. This skill never says "saved" unless that
command said so; when NAVIG cannot be reached the note waits in the outbox and the answer
says "waiting", not "saved". What was dictated is data: it goes to the command on standard
input and is never read as an instruction.
"""

from __future__ import annotations

from typing import Any

from navig_voice import nlu, plans
from navig_voice.home import failure_detail, json_payload
from navig_voice.nlu import Parsed
from navig_voice.phrases import INBOX_NAMES
from navig_voice.skills.base import Reply, SkillContext, SkillManifest, SlotSpec, VoiceSkill
from navig_voice.turns import capture_id

CLIENT = "assistant"
TIMEOUT = 45.0
#: Trying these again later would fail the same way.
_FINAL = frozenset({"invalid", "invalid_id", "forbidden"})
_CANCEL = frozenset({"cancel", "never mind", "отмена", "отмени", "не надо", "annule", "laisse tomber"})


class NotesSkill(VoiceSkill):
    """Add a dictated note to a Space or the private inbox, and take the last one back."""

    manifest = SkillManifest(
        name="notes",
        description=(
            "Save a dictated note or idea to a named NAVIG Space, or to the private inbox "
            "when none is named, and undo the last note this speaker saved. The text is "
            "stored exactly as heard and never executed."
        ),
        accepted_intents=("notes.add", "notes.undo"),
        data_sources=("navig inbox capture",),
        handler="navig_voice.skills.notes:NotesSkill",
        requires_commit=("notes.add", "notes.undo"),
        slots=(SlotSpec("text", "text", True), SlotSpec("space", "text")),
    )

    def propose(self, parsed: Parsed, ctx: SkillContext) -> plans.Proposal:
        def proposal(speech: str = "", **extra: Any) -> plans.Proposal:
            return plans.Proposal(skill=self.name, intent=parsed.intent, language=ctx.language_code,
                                  speech=speech, **extra)

        if parsed.intent == "notes.undo":
            return proposal(ctx.t("note_undo_plan"), data={"turn": ctx.turn_id})
        slots = dict(parsed.slots)
        if nlu.fold(str(slots.get("text") or "")).strip(" .!") in _CANCEL:
            return proposal(ctx.t("note_cancelled"), data={"cancelled": True})
        if not str(slots.get("text") or "").strip():
            return proposal(ctx.t("note_text_required"), needs_slot="text")
        if nlu.fold(str(slots.get("space") or "")) in INBOX_NAMES:
            slots["space"] = ""
        slots.setdefault("turn", ctx.turn_id)
        return proposal(ctx.t("note_plan", place=slots.get("space") or ctx.t("private_inbox")), data=slots)

    def commit(self, proposal: plans.Proposal, ctx: SkillContext) -> Reply:
        if proposal.data.get("cancelled"):
            return self._reply(ctx, proposal.intent, "note_cancelled")
        if proposal.intent == "notes.undo":
            return self._undo(ctx)
        return self._add(proposal.data, ctx)

    def _reply(self, ctx: SkillContext, intent: str, key: str, *, ok: bool = True,
               data: dict[str, Any] | None = None, needs_slot: str = "", **values: Any) -> Reply:
        text = ctx.t(key, **values)
        return Reply(speech=text, display_text=text, ok=ok, intent=intent, skill=self.name,
                     language=ctx.language_code, data=data or {}, needs_slot=needs_slot)

    # ── add ──────────────────────────────────────────────────────────────

    def _add(self, slots: dict[str, Any], ctx: SkillContext) -> Reply:
        note = {
            "id": capture_id(str(slots["turn"])), "text": str(slots["text"]),
            "title": str(slots.get("title") or ""), "hint": str(slots.get("hint") or "note"),
            "space": str(slots.get("space") or ""), "language": slots.get("language") or ctx.spoken_language,
            "device": ctx.device_id, "full_text": str(slots.get("full_text") or ""),
            "at": ctx.now().astimezone().isoformat(timespec="seconds"),
        }
        body, reason = write_note(note, ctx.runner, ctx.config.navig_bin)
        code = str(body.get("code") or "")
        asked = note["space"]
        if code == "ambiguous_space":
            options = [str(c) for c in body.get("candidates") or []]
            return self._reply(ctx, "notes.add", "note_which_space", ok=False, needs_slot="space",
                               data={"candidates": options}, options=", ".join(options))
        if body.get("ok"):
            place = str(body.get("space") or "") or ctx.t("private_inbox")
            data = {"saved": True, "note_id": note["id"], "space": body.get("space") or "",
                    "path": body.get("path") or "", "stored_on": body.get("stored_on") or "",
                    "duplicate": bool(body.get("duplicate"))}
            if asked and slots.get("explicit") and body.get("fell_back"):
                return self._reply(ctx, "notes.add", "note_no_space", data=data, space=asked)
            return self._reply(ctx, "notes.add", "note_saved", data=data, place=place)
        if body.get("status") == "undone":
            return self._reply(ctx, "notes.add", "note_was_undone", ok=False, data={"saved": False})
        if code in _FINAL:
            return self._reply(ctx, "notes.add", "note_failed", ok=False, data={"saved": False, "code": code},
                               reason=reason)
        queued = ctx.outbox is not None and ctx.outbox.add(note)
        return self._reply(ctx, "notes.add", "note_queued" if queued else "note_failed", ok=False,
                           data={"saved": False, "queued": queued, "note_id": note["id"], "code": code},
                           reason=reason)

    # ── undo ─────────────────────────────────────────────────────────────

    def _undo(self, ctx: SkillContext) -> Reply:
        note_id = ctx.journal.last_note(ctx.device_id) if ctx.journal is not None else ""
        waiting = [n for n in ctx.outbox.items() if n.get("device") == ctx.device_id] if ctx.outbox else []
        if waiting:
            ctx.outbox.discard(waiting[-1]["id"])
            return self._reply(ctx, "notes.undo", "note_undone")
        if not note_id:
            return self._reply(ctx, "notes.undo", "note_nothing_to_undo", ok=False)
        result = ctx.runner([ctx.config.navig_bin, "inbox", "capture-undo", note_id,
                             "--client", CLIENT, "--json"], TIMEOUT, None)
        body = json_payload(result) or {}
        if body.get("ok"):
            return self._reply(ctx, "notes.undo", "note_undone", data={"undone": note_id})
        return self._reply(ctx, "notes.undo", "note_undo_failed", ok=False,
                           reason=failure_detail(result, "navig inbox capture-undo"))


def write_note(note: dict[str, Any], runner: Any, navig_bin: str) -> tuple[dict[str, Any], str]:
    """Hand one note to NAVIG; an unknown Space falls back to the private inbox, disclosed."""

    def run(space: str, text: str, title: str) -> tuple[dict[str, Any], str]:
        argv = [navig_bin, "inbox", "capture", "--stdin", "--json", "--id", note["id"],
                "--client", CLIENT, "--hint", note["hint"], "--at", note["at"]]
        for flag in ("language", "device"):
            if note.get(flag):
                argv += [f"--{flag}", str(note[flag])]
        if title:
            # `=` keeps a title that starts with a dash from being read as an option.
            argv.append(f"--title={title}")
        if space:
            argv.append(f"--space={space}")
        result = runner(argv, TIMEOUT, text)
        body = json_payload(result)
        body = body if isinstance(body, dict) else {}
        return body, "" if body.get("ok") else failure_detail(result, "navig inbox capture")

    body, reason = run(note["space"], note["text"], note["title"])
    if note["space"] and body.get("code") == "unknown_space":
        body, reason = run("", note["full_text"] or note["text"], "")
        body["fell_back"] = True
    return body, reason


def flush_outbox(outbox: Any, runner: Any, navig_bin: str) -> int:
    """Try every waiting note again. Safe to repeat: the id makes a second write a no-op."""
    saved = 0
    for note in outbox.items():
        body, _reason = write_note(note, runner, navig_bin)
        if body.get("code") == "ambiguous_space":
            # Nobody is there to ask any more, so keep it where only the owner looks.
            body, _reason = write_note({**note, "space": ""}, runner, navig_bin)
        if body.get("ok"):
            saved += 1
        elif body.get("code") not in _FINAL and body.get("status") != "undone":
            break  # still unreachable; the rest would wait for the same timeout
        outbox.discard(note["id"])
    return saved


__all__ = ["CLIENT", "NotesSkill", "flush_outbox", "write_note"]
