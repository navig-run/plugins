"""The bridge between one Yandex Dialogs request and one fixed dispatch table.

``AliceHandler.handle()`` accepts a parsed :class:`~navig_alice.protocol.DialogsRequest`
and returns a complete Dialogs response envelope. Intents come from
:mod:`navig_alice.intents`; the dispatch table is built once per handler, so a request
can only select an action that was compiled in. Unknown utterances fall back to a help
prompt, never to a command.

Policy, in one place:

* a new session with no command → greeting (session stays open);
* ``ping`` (Dialogs' moderation probe) → a one-word answer, no dispatch;
* button payloads are decoded to declared intents only;
* successful commands end the session; help / "which device?" keep it open with
  suggestion buttons;
* every response carries ``session_state`` and one analytics event; ``user_state_update``
  is written only when ``alice.store_user_state`` is enabled (it is a side effect on
  Yandex's side, so it is opt-in);
* nothing here raises on an odd-but-valid request: the server turns a crash into an
  apology envelope, but the handler is written not to crash in the first place.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Callable

from navig_alice import protocol, speech
from navig_alice.answer import answer_to_dialog
from navig_alice.backend import Backend, Outcome
from navig_alice.config import Settings
from navig_alice.intents import (
    ASK,
    BRIEF,
    CANCEL,
    DEVICE_OFF,
    DEVICE_ON,
    DEVICE_TOGGLE,
    DEVICES,
    HELP,
    INTENT_NAMES,
    LIGHTS,
    PROVIDERS,
    SCAN,
    SET_VALUE,
    STATUS,
    STOP,
    TV,
    VACUUM,
    Intent,
    VACUUM_ACTIONS,
    parse,
    parse_button_payload,
    whitelisted_action,
)
from navig_alice.protocol import DialogsRequest

_log = logging.getLogger(__name__)

IntentHandler = Callable[[Intent, str], dict[str, Any]]

#: Suggestion chips for the greeting / help / fallback turns. Each carries a payload so
#: pressing one arrives as a declared intent, and its title also parses as the same
#: command if the user simply says it.
SUGGESTIONS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("Статус дома", {"intent": STATUS}),
    ("Список устройств", {"intent": DEVICES}),
    ("Помощь", {"intent": HELP}),
)

#: How many recent intents to keep in session state (bounded, no user content).
MAX_SESSION_INTENTS = 3


class AliceHandler:
    """Turns one Dialogs request into one Dialogs response."""

    def __init__(
        self,
        *,
        backend: Backend | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = (
            settings
            or getattr(backend, "settings", None)
            or Settings.load()
        )
        self.backend = backend or Backend(settings=self.settings)
        # The fixed dispatch table. Built from the declaration, never from input.
        self._dispatch: dict[str, IntentHandler] = {
            DEVICE_ON: self._device_on,
            DEVICE_OFF: self._device_off,
            DEVICE_TOGGLE: self._device_toggle,
            SET_VALUE: self._set_value,
            VACUUM: self._vacuum,
            STATUS: self._status,
            BRIEF: self._brief,
            ASK: self._ask,
            LIGHTS: self._lights,
            TV: self._tv,
            DEVICES: self._devices,
            PROVIDERS: self._providers,
            SCAN: self._scan,
            HELP: self._help,
            STOP: self._stop,
            CANCEL: self._cancel,
        }

    # ── entry point ─────────────────────────────────────────────────────────

    def handle(self, request: DialogsRequest) -> dict[str, Any]:
        """Dispatch one parsed request."""
        lang = speech.language_for_locale(request.locale)
        if request.is_ping:
            return self._envelope(speech.render("ping", lang=lang), end_session=True,
                                  intent="ping", ok=True)
        if request.type == "ButtonPressed":
            intent = parse_button_payload(request.payload)
            if intent is None:
                return self._fallback(lang)
            return self._route(intent, lang)
        command = request.text
        if not command:
            if request.new_session:
                return self._greeting(lang)
            return self._fallback(lang)
        intent = parse(command)
        if intent is None:
            _log.info("unmatched utterance (%d chars) → fallback", len(command))
            return self._fallback(lang)
        return self._route(intent, lang)

    # ── router ──────────────────────────────────────────────────────────────

    def _route(self, intent: Intent, lang: str) -> dict[str, Any]:
        handler = self._dispatch.get(intent.name)
        if handler is None:
            _log.info("unknown intent %r → fallback", intent.name)
            return self._fallback(lang)
        return handler(intent, lang)

    def _render_outcome(self, outcome: Outcome, lang: str, intent: str) -> dict[str, Any]:
        # One renderer for every surface: a router Answer is rendered by
        # navig_alice.answer; the pre-router structured Outcome path stays as the
        # fallback (including all three languages).
        answer = getattr(outcome, "answer", None)
        if isinstance(answer, Mapping):
            return self._answer_envelope(answer, intent)
        text = speech.render(outcome.code, outcome.params, lang)
        return self._envelope(
            text,
            end_session=True,
            intent=intent,
            ok=outcome.ok,
            detail=outcome.detail,
        )

    # ── intent handlers ─────────────────────────────────────────────────────

    def _device_on(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._device_action("on", intent, lang)

    def _device_off(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._device_action("off", intent, lang)

    def _device_toggle(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._device_action("toggle", intent, lang)

    def _device_action(self, action: str, intent: Intent, lang: str) -> dict[str, Any]:
        device = intent.slots.get("device", "").strip()
        if not device:
            return self._which_device(lang)
        return self._render_outcome(self.backend.device(action, device), lang, intent.name)

    def _set_value(self, intent: Intent, lang: str) -> dict[str, Any]:
        device = intent.slots.get("device", "").strip()
        assignment = intent.slots.get("assignment", "")
        if not assignment:
            return self._envelope(
                speech.render("ask_which_device", lang=lang), end_session=False,
                intent=SET_VALUE, ok=False, buttons=self._buttons(),
            )
        if not device:
            return self._envelope(
                speech.render("ask_which_device", lang=lang), end_session=False,
                intent=SET_VALUE, ok=False, buttons=self._buttons(),
            )
        return self._render_outcome(
            self.backend.set_value(device, assignment), lang, intent.name
        )

    def _vacuum(self, intent: Intent, lang: str) -> dict[str, Any]:
        action = intent.slots.get("action", "").strip()
        if action not in VACUUM_ACTIONS:
            return self._envelope(
                speech.render("vacuum_question", lang=lang), end_session=False,
                intent=VACUUM, ok=False,
                buttons=[protocol.button(title) for title in
                         ("Запусти пылесос", "Останови пылесос", "Верни пылесос на базу")],
            )
        outcome = self.backend.vacuum(action, intent.slots.get("device", ""))
        return self._render_outcome(outcome, lang, intent.name)

    def _status(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._render_outcome(self.backend.status(), lang, intent.name)

    def _brief(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._render_outcome(self.backend.brief(), lang, intent.name)

    def _ask(self, intent: Intent, lang: str) -> dict[str, Any]:
        query = intent.slots.get("query", "").strip()
        action = whitelisted_action(query)
        if not action:
            _log.info("Ask refused a non-whitelisted query")
            return self._envelope(
                speech.render("ask_refused", lang=lang), end_session=False,
                intent="ask", ok=False, buttons=self._readonly_buttons(),
            )
        return self._render_outcome(self.backend.ask(action), lang, intent.name)

    def _lights(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._render_outcome(self.backend.ask("lights"), lang, intent.name)

    def _tv(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._render_outcome(self.backend.ask("tv"), lang, intent.name)

    def _devices(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._render_outcome(self.backend.ask("devices"), lang, intent.name)

    def _providers(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._render_outcome(self.backend.ask("providers"), lang, intent.name)

    def _scan(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._render_outcome(self.backend.ask("scan"), lang, intent.name)

    def _help(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._envelope(
            speech.render("help", lang=lang), end_session=False, intent="help", ok=True,
            buttons=self._buttons(),
        )

    def _stop(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._envelope(speech.render("stop", lang=lang), end_session=True,
                              intent="stop", ok=True)

    def _cancel(self, intent: Intent, lang: str) -> dict[str, Any]:
        return self._envelope(speech.render("cancel", lang=lang), end_session=True,
                              intent="cancel", ok=True)

    # ── non-command turns ───────────────────────────────────────────────────

    def _greeting(self, lang: str) -> dict[str, Any]:
        return self._envelope(
            speech.render("greeting", lang=lang), end_session=False, intent="greeting",
            ok=True, buttons=self._buttons(),
        )

    def _which_device(self, lang: str) -> dict[str, Any]:
        return self._envelope(
            speech.render("which_device", lang=lang), end_session=False,
            intent="which_device", ok=False, buttons=self._buttons(),
        )

    def _fallback(self, lang: str) -> dict[str, Any]:
        return self._envelope(
            speech.render("fallback", lang=lang), end_session=False, intent="fallback",
            ok=False, buttons=self._buttons(),
        )

    # ── response shaping ────────────────────────────────────────────────────

    def _buttons(self) -> list[dict[str, Any]]:
        return [protocol.button(title, payload=payload) for title, payload in SUGGESTIONS]

    def _readonly_buttons(self) -> list[dict[str, Any]]:
        return [
            protocol.button("Статус дома", payload={"intent": STATUS}),
            protocol.button("Список устройств", payload={"intent": DEVICES}),
            protocol.button("Провайдеры", payload={"intent": PROVIDERS}),
        ]

    def _envelope(
        self,
        text: str,
        *,
        end_session: bool,
        intent: str,
        ok: bool,
        buttons: list[dict[str, Any]] | None = None,
        detail: str = "",
    ) -> dict[str, Any]:
        session_state, user_state, analytics = self._sections(intent, ok, detail)
        return protocol.response(
            text,
            tts=protocol.tts_from_text(text),
            end_session=end_session,
            buttons=buttons,
            session_state=session_state,
            user_state_update=user_state,
            analytics_data=analytics,
        )

    def _answer_envelope(self, answer: Mapping[str, Any], intent: str) -> dict[str, Any]:
        """Render a core Answer, carrying the handler's session/analytics policy."""
        session_state, user_state, analytics = self._sections(
            intent, bool(answer.get("ok", True)), ""
        )
        return answer_to_dialog(
            answer,
            session_state=session_state,
            user_state_update=user_state,
            analytics_data=analytics,
        )

    def _sections(
        self, intent: str, ok: bool, detail: str
    ) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
        """The response sections every turn carries (state, opt-in user state, analytics)."""
        session_state: dict[str, Any] = {"v": 1, "intent": intent, "ok": bool(ok)}
        if detail:
            session_state["detail"] = protocol.truncate(detail, 200)
        analytics = protocol.analytics(
            protocol.analytics_event(
                "alice_intent", {"intent": intent, "ok": bool(ok)}
            )
        )
        user_state: dict[str, Any] | None = None
        if self.settings.store_user_state:
            user_state = {"v": 1, "last_intent": intent, "last_ok": bool(ok)}
        return session_state, user_state, analytics


def declared_intents() -> tuple[str, ...]:
    """The intents the dispatch table must cover (used by tests and the model)."""
    return INTENT_NAMES
