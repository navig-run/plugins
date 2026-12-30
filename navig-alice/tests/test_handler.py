"""Request handling: the fixed dispatch table, language, state and session policy."""

from __future__ import annotations

import pytest

from navig_alice import intents, protocol
from navig_alice.backend import Outcome
from navig_alice.config import Settings
from navig_alice.handler import SUGGESTIONS, AliceHandler, declared_intents
from navig_alice.testkit import build_button_request, build_ping_request, build_request


def handler_for(fake_backend, **kwargs) -> AliceHandler:
    backend = fake_backend(**kwargs)
    return AliceHandler(backend=backend)


def speak(fake_backend, phrase: str, *, locale: str = "ru-RU", **kwargs):
    backend = fake_backend()
    handler = AliceHandler(backend=backend)
    request = protocol.parse_request(build_request(phrase, locale=locale))
    response = handler.handle(request)
    assert protocol.validate_response(response) == []
    return backend, response


def text_of(response: dict) -> str:
    return response["response"]["text"]


# ── session lifecycle ───────────────────────────────────────────────────────


def test_a_new_session_without_a_phrase_greets_with_suggestions(fake_backend):
    backend, response = speak(fake_backend, "")
    assert "NAVIG" in text_of(response)
    assert response["response"]["end_session"] is False
    assert [item["title"] for item in response["response"]["buttons"]] == [
        title for title, _ in SUGGESTIONS
    ]
    assert backend.calls == []


def test_ping_is_answered_without_dispatch(fake_backend):
    backend = fake_backend()
    handler = AliceHandler(backend=backend)
    response = handler.handle(protocol.parse_request(build_ping_request()))
    assert text_of(response) in ("Ок.", "Okay.")
    assert backend.calls == []
    assert protocol.validate_response(response) == []


def test_an_unknown_phrase_gets_a_helpful_fallback(fake_backend):
    backend, response = speak(fake_backend, "сделай мне сэндвич")
    assert "Не понял" in text_of(response)
    assert response["response"]["end_session"] is False
    assert backend.calls == []


def test_a_button_payload_with_an_unknown_intent_gets_the_fallback(fake_backend):
    backend = fake_backend()
    handler = AliceHandler(backend=backend)
    request = protocol.parse_request(build_button_request({"intent": "rm_rf"}))
    response = handler.handle(request)
    assert "Не понял" in text_of(response)
    assert backend.calls == []


# ── device actions ──────────────────────────────────────────────────────────


def test_device_on_dispatches_the_spoken_phrase(fake_backend):
    backend, response = speak(fake_backend, "включи лампу")
    assert ("device", "on", "лампу") in backend.calls
    assert "Включил лампу" in text_of(response)
    assert response["response"]["end_session"] is True


def test_device_off_dispatches_off(fake_backend):
    backend, _ = speak(fake_backend, "выключи свет")
    assert ("device", "off", "свет") in backend.calls


def test_device_toggle_dispatches_toggle(fake_backend):
    backend, _ = speak(fake_backend, "переключи лампу")
    assert ("device", "toggle", "лампу") in backend.calls


def test_a_bare_on_verb_asks_which_device(fake_backend):
    backend, response = speak(fake_backend, "включи")
    assert "Какое устройство" in text_of(response)
    assert response["response"]["end_session"] is False
    assert backend.calls == []


def test_a_button_payload_can_turn_a_device_on(fake_backend):
    backend = fake_backend()
    handler = AliceHandler(backend=backend)
    request = protocol.parse_request(
        build_button_request({"intent": "device_on", "device": "лампа"})
    )
    response = handler.handle(request)
    assert ("device", "on", "лампа") in backend.calls
    assert protocol.validate_response(response) == []


# ── set value ───────────────────────────────────────────────────────────────


def test_set_value_dispatches_the_assignment(fake_backend):
    backend, _ = speak(fake_backend, "поставь лампу на 40")
    assert ("set_value", "лампу", "brightness=40") in backend.calls


def test_set_value_without_a_device_asks_which_one(fake_backend):
    backend, response = speak(fake_backend, "яркость 40")
    assert "У какого устройства" in text_of(response)
    assert response["response"]["end_session"] is False
    assert backend.calls == []


def test_set_value_with_an_out_of_range_value_asks_again(fake_backend):
    backend, response = speak(fake_backend, "яркость 300")
    assert "значение" in text_of(response)
    assert backend.calls == []
    assert response["response"]["end_session"] is False


def test_set_value_with_a_device_dispatches_it(fake_backend):
    backend, response = speak(fake_backend, "поставь лампу на 30")
    assert ("set_value", "лампу", "brightness=30") in backend.calls
    assert "процентов" in text_of(response)


# ── vacuum ──────────────────────────────────────────────────────────────────


def test_vacuum_dispatches_the_action(fake_backend):
    backend, response = speak(fake_backend, "запусти пылесос")
    assert ("vacuum", "start", "") in backend.calls
    assert "уборку" in text_of(response)


def test_a_bare_vacuum_word_asks_for_an_action(fake_backend):
    backend, response = speak(fake_backend, "пылесос")
    assert "Что сделать" in text_of(response)
    assert response["response"]["end_session"] is False
    assert backend.calls == []


# ── read-only intents ───────────────────────────────────────────────────────


def test_status_reads_the_backend(fake_backend):
    backend, response = speak(fake_backend, "статус")
    assert ("status",) in backend.calls
    assert "Дома" in text_of(response)


def test_brief_reads_the_backend(fake_backend):
    backend, response = speak(fake_backend, "брифинг")
    assert ("brief",) in backend.calls
    assert "Сводка" in text_of(response)


@pytest.mark.parametrize(("phrase", "action"), [
    ("какие лампы", "lights"),
    ("телевизор включен", "tv"),
    ("устройства", "devices"),
    ("провайдеры", "providers"),
    ("просканируй сеть", "scan"),
])
def test_read_only_intents_use_the_whitelisted_ask(fake_backend, phrase, action):
    backend, _ = speak(fake_backend, phrase)
    assert ("ask", action) in backend.calls


def test_ask_dispatches_a_whitelisted_query(fake_backend):
    backend, _ = speak(fake_backend, "проверь статус")
    assert ("ask", "status") in backend.calls


def test_ask_refuses_anything_not_whitelisted(fake_backend):
    backend, response = speak(fake_backend, "проверь что-нибудь")
    assert "не выполняю" in text_of(response)
    assert backend.calls == []
    assert response["response"]["end_session"] is False


# ── built-ins ───────────────────────────────────────────────────────────────


def test_help_keeps_the_session_open(fake_backend):
    _, response = speak(fake_backend, "помощь")
    assert response["response"]["end_session"] is False
    assert "включаю" in text_of(response)


def test_stop_ends_the_session(fake_backend):
    _, response = speak(fake_backend, "стоп")
    assert response["response"]["end_session"] is True


def test_cancel_ends_the_session(fake_backend):
    _, response = speak(fake_backend, "отмена")
    assert response["response"]["end_session"] is True


# ── failures, state and analytics ───────────────────────────────────────────


def test_a_backend_failure_is_spoken_with_the_install_hint(fake_backend):
    backend = fake_backend(outcomes={
        "device": Outcome(False, "no_home", {"command": "navig home on lamp"}),
    })
    handler = AliceHandler(backend=backend)
    response = handler.handle(protocol.parse_request(build_request("включи лампу")))
    assert "Управление домом не установлено" in text_of(response)
    assert "plugins/navig-home" in text_of(response)
    assert response["session_state"]["ok"] is False
    assert protocol.validate_response(response) == []


def test_a_failure_still_ends_the_session(fake_backend):
    backend = fake_backend(outcomes={"status": Outcome(False, "status_none")})
    handler = AliceHandler(backend=backend)
    response = handler.handle(protocol.parse_request(build_request("статус")))
    assert response["response"]["end_session"] is True


def test_every_response_carries_session_state_and_analytics(fake_backend):
    _, response = speak(fake_backend, "статус")
    assert response["session_state"]["intent"] == "status"
    assert response["session_state"]["v"] == 1
    assert response["analytics"]["events"][0]["name"] == "alice_intent"
    assert response["analytics"]["events"][0]["value"]["ok"] is True


def test_user_state_is_not_written_by_default(fake_backend):
    _, response = speak(fake_backend, "статус")
    assert "user_state_update" not in response


def test_user_state_is_written_when_configured(fake_backend):
    backend = fake_backend(settings=Settings(store_user_state=True))
    handler = AliceHandler(backend=backend)
    response = handler.handle(protocol.parse_request(build_request("статус")))
    assert response["user_state_update"]["last_intent"] == "status"


def test_the_session_state_detail_is_bounded(fake_backend):
    backend = fake_backend(outcomes={
        "status": Outcome(False, "status_none", detail="x" * 1000),
    })
    handler = AliceHandler(backend=backend)
    response = handler.handle(protocol.parse_request(build_request("статус")))
    assert len(response["session_state"]["detail"]) <= 200


def test_a_real_backend_crash_becomes_an_apology_in_the_server_not_the_handler(fake_backend):
    class Exploding:
        settings = Settings()

        def device(self, action, device):
            raise RuntimeError("boom")

    handler = AliceHandler(backend=Exploding())
    # The handler itself does not catch backend crashes; the server does (tested there).
    with pytest.raises(RuntimeError):
        handler.handle(protocol.parse_request(build_request("включи лампу")))


# ── language ────────────────────────────────────────────────────────────────


def test_an_english_locale_answers_in_english(fake_backend):
    backend = fake_backend(outcomes={
        "device": Outcome(True, "device_on", {"action": "on", "device": "lamp"}),
    })
    handler = AliceHandler(backend=backend)
    request = protocol.parse_request(build_request("turn on the lamp", locale="en-US"))
    assert "Turned on lamp" in text_of(handler.handle(request))


def test_a_french_locale_answers_in_french(fake_backend):
    backend = fake_backend(outcomes={
        "device": Outcome(True, "device_on", {"action": "on", "device": "lampe"}),
    })
    handler = AliceHandler(backend=backend)
    request = protocol.parse_request(build_request("allume la lampe", locale="fr-FR"))
    assert "J'ai allumé" in text_of(handler.handle(request))


def test_an_unknown_locale_falls_back_to_russian(fake_backend):
    backend = fake_backend(outcomes={
        "device": Outcome(True, "device_on", {"action": "on", "device": "lamp"}),
    })
    handler = AliceHandler(backend=backend)
    request = protocol.parse_request(build_request("turn on the lamp", locale="de-DE"))
    assert "Включил" in text_of(handler.handle(request))


# ── wiring contract ─────────────────────────────────────────────────────────


def test_the_dispatch_table_covers_every_declared_intent(fake_backend):
    handler = AliceHandler(backend=fake_backend())
    assert set(handler._dispatch) == set(intents.INTENT_NAMES)
    assert declared_intents() == intents.INTENT_NAMES


def test_an_empty_phrase_in_an_ongoing_session_gets_the_fallback(fake_backend):
    backend = fake_backend()
    handler = AliceHandler(backend=backend)
    body = build_request("", new_session=False)
    response = handler.handle(protocol.parse_request(body))
    assert "Не понял" in text_of(response)


def test_a_request_without_a_command_but_a_button_payload_is_routed(fake_backend):
    backend = fake_backend()
    handler = AliceHandler(backend=backend)
    request = protocol.parse_request(
        build_button_request({"intent": "status"}, command="")
    )
    response = handler.handle(request)
    assert ("status",) in backend.calls
    assert protocol.validate_response(response) == []
