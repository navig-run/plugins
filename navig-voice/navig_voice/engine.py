"""The dialog manager: one turn in, one three-channel reply out.

The shape is the same one a device-side voice stack uses, sized for NAVIG:

``text → NLU → skill → (plan | commit | answer) → Reply``

Turn handling, in order:

1. A wake phrase a transcription may include ("hey NAVIG, …") is stripped.
2. The **NAVIG Reflex** is asked first, through the ``navig ask`` JSON contract
   (:mod:`navig_voice.router`): a confident tool plan either commits (``fast``),
   or comes back as a plan + ``commit_token`` (``--plan``, destructive, or the
   ``safe``/``campaign`` profiles). If the core CLI is absent, pre-Reflex, or
   declines the utterance, step 3 runs unchanged — no dead ends.
3. The rules NLU matches an intent. If the previous turn asked for a slot ("which
   device?"), an otherwise-unknown utterance is that slot's value — slot filling,
   not a new intent.
4. A pronoun ("turn it off") resolves to the last device of the session.
5. The skill routes by manifest. Read-only intents go to ``handle``. State-changing
   intents go through ``propose`` (pure) and then either ``commit`` (single,
   reversible action) or a persisted confirmation plan (destructive batch, or a
   caller asking for ``--plan``). The local plan table remains the fallback for a
   token the router does not own.
6. The reply is annotated with intent/skill/language and the session is updated.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import replace
from typing import Any, Callable

from navig_voice import i18n, nlu, paths, plans as plans_mod
from navig_voice.alarms import AlarmStore
from navig_voice.config import VoiceConfig
from navig_voice.home import HomeClient
from navig_voice.persona import Persona, load_persona
from navig_voice.profile import ProfileStore
from navig_voice.resolve import Resolver, SlotResolution
from navig_voice.router import RouterClient, plan_from_answer
from navig_voice.session import SessionState
from navig_voice.skills import builtin_registry
from navig_voice.skills.alarms import due_replies as alarm_due_replies
from navig_voice.skills.base import Reply, SkillContext, SkillRegistry, VoiceSkill
from navig_voice.skills.timers import due_replies as timer_due_replies
from navig_voice.store import StateError
from navig_voice.turns import Outbox, TurnJournal, valid_turn_id
from navig_voice.timers import TimerStore

_log = logging.getLogger(__name__)

#: Which permission of a speaker each skill needs. Time, help, persona and the reply
#: language need none.
SKILL_CAPABILITY = {
    "notes": "notes", "timers": "timers", "alarms": "timers", "home": "home", "status": "home",
    "pc": "pc", "media": "media", "chat": "chat", "session": "session",
}
#: Every configured speaker may switch its own reply language.
ALWAYS = frozenset({"session"})
#: Turns with a lasting effect. Only these are journaled, so a question that was merely
#: asked leaves no trace on disk.
EFFECTS = frozenset({"notes", "timers", "alarms", "home", "pc", "media"})
#: The core router knows none of these; asking it first would only add its delay.
_PLAY_VERBS = ("play", "put on", "turn on", "start", "mets", "met", "lance", "allume", "joue", "включи", "поставь",
               "запусти")
LOCAL_ONLY = ("notes.", "pc.", "media.", "session.", "chat.")


class VoiceEngine:
    """The dialog manager. Construct directly in tests; :meth:`from_config` for real runs."""

    def __init__(
        self,
        *,
        config: VoiceConfig | None = None,
        registry: SkillRegistry | None = None,
        home: HomeClient | None = None,
        timers: TimerStore | None = None,
        alarms: AlarmStore | None = None,
        resolver: Resolver | None = None,
        profile: ProfileStore | None = None,
        persona: Persona | None = None,
        plan_store: plans_mod.PlanStore | None = None,
        session: SessionState | None = None,
        router: RouterClient | None = None,
        device: Any = None,
        runner: Any = None,
        player: Any = None,
        ai: Any = None,
    ) -> None:
        self.config = config or VoiceConfig()
        self.registry = registry or builtin_registry()
        self.home = home if home is not None else HomeClient(navig_bin=self.config.navig_bin)
        self.timers = timers or TimerStore()
        self.alarms = alarms or AlarmStore()
        self.resolver = resolver or Resolver(self.home)
        self.profile = profile or ProfileStore()
        self.persona = persona or load_persona(self.config.persona_name)
        self.plans = plan_store or plans_mod.PlanStore()
        self.session = session or SessionState()
        #: The core NAVIG Reflex, or ``None`` for a purely local engine (tests and a
        #: standalone install without the core CLI). Built by :meth:`from_config`.
        self.router = router
        self._last_language = i18n.normalise_language(self.config.language)
        #: The speaker's profile. ``None`` is the owner's own terminal: no restrictions.
        self.device = device
        self.player = player
        self.ai = ai
        #: Without a profile: ``None`` is the owner's own terminal, a set is a caller that
        #: cannot be told apart from a guest (the HTTP server).
        self.allow: frozenset[str] | None = None
        #: Set by the runtime; true once the turn was muted or stopped.
        self.cancelled: Callable[[], bool] = lambda: False
        self._runner = runner
        self._turn_id = ""

    @property
    def runner(self) -> Any:
        if self._runner is None:
            from navig_voice.tts import run_process  # noqa: PLC0415

            self._runner = run_process
        return self._runner

    @classmethod
    def from_config(cls, config: VoiceConfig | None = None) -> "VoiceEngine":
        """Build the real engine: CLI home backend, NAVIG Reflex, on-disk state."""
        settings = config or VoiceConfig.load()
        home = HomeClient(navig_bin=settings.navig_bin, timeout=settings.home_timeout)
        router = RouterClient(
            navig_bin=settings.navig_bin,
            profile=settings.router_profile,
            timeout=max(settings.home_timeout, 10.0),
        )
        return cls(config=settings, home=home, resolver=Resolver(home), router=router)

    # ── public turn API ──────────────────────────────────────────────────

    def ask(
        self,
        text: str,
        language: str | None = None,
        *,
        force_plan: bool = False,
        confirm_token: str = "",
        turn_id: str = "",
    ) -> Reply:
        """Run one text turn. Repeating a *turn_id* never repeats its effect."""
        if confirm_token:
            return self.confirm(confirm_token, text=str(text or ""))
        spoken = nlu.strip_wake_phrase(str(text or ""))
        if not spoken.strip():
            lang = i18n.normalise_language(language or self.config.language)
            text_out = i18n.t("empty_hearing", lang)
            return Reply(ok=False, speech=text_out, display_text=text_out, language=lang)
        self._turn_id = turn_id if valid_turn_id(turn_id) else secrets.token_hex(12)
        parsed = self._parse(spoken, language)
        skill = self.registry.for_intent(parsed.intent)
        journaled = skill is not None and skill.name in EFFECTS and not force_plan
        device = self.device.id if self.device is not None else ""
        journal = TurnJournal()
        if journaled:
            replayed = self._replay(journal, parsed)
            if replayed is not None:
                return replayed
            journal.start(self._turn_id, parsed.intent, device)
        reply = self._dispatch(parsed, force_plan=force_plan)
        if journaled:
            journal.finish(self._turn_id, parsed.intent, reply.as_dict(), device)
        self._update_session(parsed, reply)
        return reply

    def _replay(self, journal: TurnJournal, parsed: nlu.Parsed) -> Reply | None:
        """The answer for a turn id seen before, or ``None`` to run it."""
        entry = journal.lookup(self._turn_id)
        if entry is None:
            return None
        if entry.get("state") == "done" and not (entry["reply"].get("data") or {}).get("queued"):
            return Reply.from_dict(entry["reply"])
        if parsed.intent == "notes.add":
            return None  # its capture id makes a second attempt the same note
        text = i18n.t("turn_uncertain", parsed.language)
        return Reply(ok=False, speech=text, display_text=text, intent=parsed.intent,
                     language=parsed.language, data={"uncertain": True})

    def plan(self, text: str, language: str | None = None) -> Reply:
        """Plan a turn without executing it — the pure ``/run`` half."""
        return self.ask(text, language, force_plan=True)

    def confirm(self, token: str, text: str = "") -> Reply:
        """Execute a plan's proposal exactly once; a retry replays the stored result.

        *text* is the original utterance when the caller still has it; it is sent
        with a router commit because ``navig ask`` keeps QUESTION as a positional.
        """
        lang = self._announce_language()
        try:
            plan, fresh = self.plans.claim(token)
        except plans_mod.PlanError as exc:
            # Not a local plan: the token may belong to the core NAVIG Reflex
            # (printed by `navig ask --plan`). Commit it there, exactly once.
            routed = self._router_confirm(str(token or ""), lang, text=text)
            if routed is not None:
                return routed
            text = i18n.t("confirm_unknown", lang)
            return Reply(
                ok=False,
                speech=text,
                display_text=text,
                language=lang,
                data={"error": str(exc)},
            )
        if not fresh:
            if plan.result:
                return Reply.from_dict(plan.result)
            text = i18n.t("confirm_already_done", lang)
            return Reply(
                ok=False,
                speech=text,
                display_text=text,
                language=lang,
                data={"state": plan.state},
            )
        proposal = plan.proposal
        skill = self.registry.get(proposal.skill)
        if skill is None:
            text = i18n.t("confirm_unknown", lang)
            self.plans.finish(token, {"ok": False, "speech": text}, ok=False)
            return Reply(ok=False, speech=text, display_text=text, language=lang)
        context = self._context(proposal.language, SlotResolution())
        try:
            reply = skill.commit(proposal, context)
        except StateError as exc:
            reply = self._state_error(exc, proposal.language, proposal.intent)
        except Exception as exc:  # noqa: BLE001 - a commit must answer, not traceback
            _log.exception("commit failed for plan %s", token)
            reply = self._state_error(
                StateError(f"{type(exc).__name__}: {exc}"), proposal.language, proposal.intent
            )
        self.plans.finish(token, reply.as_dict(), ok=reply.ok)
        return reply

    def due_announcements(self, now: Any = None) -> list[Reply]:
        """Timer and alarm lines that came due, in the language of the last turn."""
        language = self._announce_language()
        replies = timer_due_replies(self.timers, language, now)
        replies.extend(alarm_due_replies(self.alarms, language, now))
        return replies

    def skills(self) -> list[dict[str, Any]]:
        """The tool manifest published by ``GET /skills``."""
        return [skill.as_dict() for skill in self.registry.all()
                if self._may(SKILL_CAPABILITY.get(skill.name, "")) or skill.name not in SKILL_CAPABILITY]

    def describe(self) -> dict[str, Any]:
        """Diagnostics for ``voice doctor --json`` / server ``/health``."""
        router: dict[str, Any] | None = None
        if self.router is not None:
            router = {
                "profile": self.router.profile,
                # Cached only: a health read must never spawn `navig ask --help`.
                "available": self.router.known_available,
            }
        return {
            "config": self.config.public_dict(),
            "paths": paths.describe(),
            "skills": [skill.name for skill in self.registry.all()],
            "session": self.session.as_dict(),
            "persona": {"name": self.persona.name, "problem": self.persona.problem},
            "router": router,
        }

    # ── parsing with session memory ─────────────────────────────────────

    def _parse(self, text: str, language: str | None) -> nlu.Parsed:
        if self.session.waiting and self.session.pending_slot == "text":
            # The next sentence IS the note, whatever it says ("turn everything off").
            slots = {**self.session.pending_slots, "text": text, "title": text[:120]}
            return nlu.Parsed(self.session.pending_intent, nlu.resolve_language(language, text), slots,
                              0.95, nlu.normalize(text), text)
        parsed = self._station(nlu.parse(text, language))
        if parsed.intent == "notes.add":
            # A question ("which Space?") must not cost the note its identity.
            parsed = replace(parsed, slots={"turn": self._turn_id, "language": parsed.language, **parsed.slots})
        if parsed.intent == nlu.UNKNOWN_INTENT and self.session.waiting:
            filled = self._fill_pending(text, parsed.language)
            if filled is not None:
                parsed = filled
        if "device" in parsed.slots:
            slots = dict(parsed.slots)
            refined = self.session.resolve_reference(str(slots.get("device") or ""))
            if refined != slots.get("device"):
                slots["device"] = refined
                parsed = replace(parsed, slots=slots)
        return parsed

    def _station(self, parsed: nlu.Parsed) -> nlu.Parsed:
        """"Turn on France Inter" is the owner's radio station, not a lamp of that name."""
        if parsed.intent != nlu.UNKNOWN_INTENT and (parsed.intent, parsed.slot("action")) != ("home.power", "on"):
            return parsed
        words = nlu.fold(parsed.normalized)
        for name in self.config.radio:
            station = " ".join(nlu.fold(nlu.normalize(name)).split())
            if station and words in {f"{verb} {station}" for verb in _PLAY_VERBS}:
                return replace(parsed, intent="media.play", slots={"query": name, "type": "radio"})
        return parsed

    def _fill_pending(self, text: str, language: str) -> nlu.Parsed | None:
        slot = self.session.pending_slot
        said = nlu.strip_wake_phrase(text)
        if slot == "device":
            value = nlu.clean_device(said)
        else:
            value = nlu.clean_label(said)
        if not value:
            return None
        slots = dict(self.session.pending_slots)
        slots[slot] = value
        return nlu.Parsed(
            intent=self.session.pending_intent,
            language=self.session.pending_language or language,
            slots=slots,
            confidence=0.9,
            normalized=nlu.normalize(said),
            raw=text,
        )

    # ── dispatch ─────────────────────────────────────────────────────────

    def _dispatch(self, parsed: nlu.Parsed, *, force_plan: bool) -> Reply:
        # The NAVIG Reflex goes first and is *replaceable*: `None` means "unavailable,
        # pre-Reflex, or no tool matched", and the local NLU/skills path below runs
        # exactly as it did before the router existed.
        refused = self._not_allowed(parsed)
        if refused is not None:
            return self._annotate(refused, parsed)
        if parsed.intent == nlu.UNKNOWN_INTENT and self._may("chat") and self.device is not None:
            parsed = replace(parsed, intent="chat.ask")
        routed = (None if parsed.intent.startswith(LOCAL_ONLY)
                  else self._router_turn(parsed, force_plan=force_plan))
        if routed is not None:
            return self._annotate(routed, parsed)
        skill = self.registry.for_intent(parsed.intent)
        if skill is None:
            skill = self.registry.get("help")
        if skill is None:  # pragma: no cover - the registry always has help
            return self._state_error(StateError("no skills registered"), parsed.language)
        resolved = (
            self.resolver.resolve(parsed) if skill.name == "home" else SlotResolution()
        )
        context = self._context(parsed.language, resolved)
        try:
            proposal = skill.propose(parsed, context)
        except StateError as exc:
            return self._state_error(exc, parsed.language, parsed.intent)
        if proposal is not None:
            if proposal.needs_slot:
                text = proposal.speech or i18n.t("home_device_required", parsed.language)
                return self._annotate(
                    Reply(
                        speech=text,
                        display_text=proposal.display_text or text,
                        intent=parsed.intent,
                        skill=skill.name,
                        language=proposal.language,
                        data=dict(proposal.data),
                        needs_slot=proposal.needs_slot,
                        suggestions=proposal.suggestions,
                    ),
                    parsed,
                )
            if force_plan or proposal.destructive:
                return self._plan_reply(parsed, proposal, context)
            if self.cancelled():
                return self._annotate(self._stopped(parsed), parsed)
            try:
                reply = skill.commit(proposal, context)
            except StateError as exc:
                return self._state_error(exc, parsed.language, parsed.intent)
            return self._annotate(reply, parsed)
        try:
            reply = skill.handle(parsed, context)
        except StateError as exc:
            return self._state_error(exc, parsed.language, parsed.intent)
        return self._annotate(reply, parsed)

    def _may(self, capability: str) -> bool:
        if self.device is not None:
            return capability in ALWAYS or capability in self.device.allow
        return self.allow is None or capability in self.allow

    def _not_allowed(self, parsed: nlu.Parsed) -> Reply | None:
        """Refuse what the owner did not allow for this speaker, before anything runs."""
        skill = self.registry.for_intent(parsed.intent)
        needed = SKILL_CAPABILITY.get(skill.name if skill else "")
        # Anyone in the room can speak, so a speaker never rewrites the owner's profile.
        private = self.device is not None and parsed.intent == "profile.set_name"
        if not private and (needed is None or self._may(needed)):
            return None
        language = self._reply_language(parsed.language)
        text = i18n.t("not_allowed", language)
        return Reply(ok=False, speech=text, display_text=text, intent=parsed.intent, language=language,
                     data={"code": "not_allowed", "needs": needed or "owner"})

    def _stopped(self, parsed: nlu.Parsed) -> Reply:
        text = i18n.t("turn_stopped", parsed.language)
        return Reply(ok=False, speech=text, display_text=text, intent=parsed.intent,
                     language=parsed.language, data={"cancelled": True})

    def _reply_language(self, spoken: str) -> str:
        return self.session.reply_language or i18n.normalise_language(spoken)

    def _plan_reply(
        self, parsed: nlu.Parsed, proposal: plans_mod.Proposal, context: SkillContext
    ) -> Reply:
        plan = self.plans.create(proposal)
        command = f'navig assistant ask "{parsed.raw}" --confirm {plan.token}'
        suffix = i18n.t("confirm_suffix", proposal.language, command=command)
        speech = f"{proposal.speech} {suffix}".strip()
        data = dict(proposal.data)
        data.update(
            {
                "requires_confirmation": True,
                "token": plan.token,
                "plan": plan.as_dict(),
                "destructive": proposal.destructive,
            }
        )
        return self._annotate(
            Reply(
                speech=speech,
                display_text=proposal.display_text or speech,
                intent=parsed.intent,
                skill=proposal.skill,
                language=proposal.language,
                data=data,
                suggestions=proposal.suggestions,
                plan=plan.as_dict(),
            ),
            parsed,
            skill_name=proposal.skill,
        )

    # ── NAVIG Reflex ──────────────────────────────────────────────────────

    def _router_turn(self, parsed: nlu.Parsed, *, force_plan: bool) -> Reply | None:
        """Answer through the core NAVIG Reflex, or ``None`` to use local skills.

        Only the **deterministic** half of the CLI is used: a pure ``--plan`` names
        the tool first, then ``--commit`` (mutating, exactly once) or
        ``--plan --execute`` (read-only) performs it. An utterance the router does
        not match never reaches the core ``ask_ai`` LLM fallback — the local
        NLU/skills path handles it exactly as before.
        """
        client = self.router
        if client is None:
            return None
        text = str(parsed.raw or "").strip()
        if not text:
            return None
        if not client.available():
            _log.debug("reflex router unavailable: %s", client.unavailable())
            return None
        plan_answer = client.plan(text)
        if plan_answer is None:
            return None
        plan = plan_from_answer(plan_answer) or {}
        if not str(plan.get("tool") or ""):
            return None  # the router declined — keep the local path
        token = str(plan.get("token") or "")
        destructive = bool(plan.get("destructive"))
        # A tool without a commit token is read-only and executes deterministically.
        read_only = bool(plan.get("read_only")) or not bool(token)
        keep_plan = bool(
            force_plan
            or destructive
            or (not read_only and client.profile in ("safe", "campaign"))
        )
        if keep_plan:
            return self._router_reply(plan_answer, needs_confirmation=True)
        if not read_only:
            committed = client.commit(token, text=text)
            if committed is not None:
                return self._router_reply(committed)
            # The commit failed or replayed without an Answer: show the plan, honestly.
            return self._router_reply(plan_answer, needs_confirmation=True)
        executed = client.execute(text)
        if executed is not None:
            return self._router_reply(executed)
        return self._router_reply(plan_answer, needs_confirmation=bool(token))

    def _router_confirm(self, token: str, language: str, text: str = "") -> Reply | None:
        """Commit a core-router token the local plan table does not own."""
        client = self.router
        if client is None or not token or not client.available():
            return None
        answer = client.commit(token, text=text)
        if answer is None:
            if not client.last_error:
                return None
            text = i18n.t("state_error", language, detail=client.last_error)
            return Reply(
                ok=False,
                speech=text,
                display_text=text,
                language=language,
                data={"error": client.last_error, "token": token},
            )
        return self._router_reply(answer, language=language)

    def _router_reply(
        self,
        answer: dict[str, Any],
        *,
        language: str = "",
        needs_confirmation: bool = False,
    ) -> Reply:
        """Convert the core Answer envelope into this surface's :class:`Reply`."""
        plan = plan_from_answer(answer) or {}
        raw_data = answer.get("data")
        data = dict(raw_data) if isinstance(raw_data, dict) else {}
        if plan:
            data.setdefault("plan", plan)
        if needs_confirmation:
            token = str(plan.get("token") or "")
            data.update(
                {
                    "requires_confirmation": True,
                    "destructive": bool(plan.get("destructive")),
                }
            )
            if token:
                data["token"] = token
        return Reply(
            ok=bool(answer.get("ok", True)),
            speech=str(answer.get("speech") or ""),
            display_text=str(answer.get("display_text") or ""),
            intent=str(answer.get("intent") or data.pop("intent", "")),
            skill=str(answer.get("skill") or data.pop("skill", "") or "router"),
            language=language or str(answer.get("language") or ""),
            data=data,
            directives=[
                item for item in (answer.get("directives") or []) if isinstance(item, dict)
            ],
            suggestions=tuple(str(item) for item in (answer.get("suggestions") or ())),
            plan=plan or None,
            table=answer.get("table") if isinstance(answer.get("table"), dict) else None,
            json=answer.get("json"),
        )

    # ── helpers ──────────────────────────────────────────────────────────

    def _context(self, language: str, resolved: SlotResolution) -> SkillContext:
        return SkillContext(
            language=self._reply_language(language),
            config=self.config,
            home=self.home,
            timers=self.timers,
            alarms=self.alarms,
            resolver=self.resolver,
            persona=self.persona,
            profile=self.profile,
            session=self.session,
            resolved=resolved,
            turn_id=self._turn_id,
            device_id=self.device.id if self.device is not None else "",
            spoken_language=i18n.normalise_language(language),
            allow=self.device.allow if self.device is not None else None,
            chat_model=self.device.chat_model if self.device is not None else "",
            cloud_chat=self.device.cloud_chat if self.device is not None else True,
            runner=self.runner,
            journal=TurnJournal(),
            outbox=Outbox(),
            player=self.player,
            ai=self.ai,
        )

    def _annotate(
        self, reply: Reply, parsed: nlu.Parsed, skill_name: str | None = None
    ) -> Reply:
        language = reply.language or parsed.language
        if not reply.speech:
            reply.speech = i18n.t("empty_hearing", language)
        if not reply.display_text:
            reply.display_text = reply.speech
        if not reply.intent:
            reply.intent = parsed.intent
        if not reply.skill:
            reply.skill = skill_name or ""
        reply.language = i18n.normalise_language(language)
        self._last_language = reply.language
        return reply

    def _update_session(self, parsed: nlu.Parsed, reply: Reply) -> None:
        if reply.needs_slot:
            self.session.set_pending(
                intent=parsed.intent,
                slot=reply.needs_slot,
                slots=dict(parsed.slots),
                language=parsed.language,
                skill=reply.skill,
            )
        else:
            self.session.clear_pending()
        device = str(parsed.slot("device", "") or "")
        if device and not self.session.waiting:
            self.session.record(parsed.intent, reply.skill, device=device)

    def _announce_language(self) -> str:
        if self.config.language in i18n.LANGUAGES:
            return self.config.language
        return self._last_language

    def _state_error(
        self, exc: Exception, language: str | None, intent: str = ""
    ) -> Reply:
        lang = i18n.normalise_language(language)
        text = i18n.t("state_error", lang, detail=str(exc))
        return Reply(
            ok=False,
            speech=text,
            display_text=text,
            intent=intent,
            language=lang,
            data={"error": str(exc)},
        )


__all__ = ["VoiceEngine", "VoiceSkill"]
