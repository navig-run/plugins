"""The dispatch layer: fixed argv, backend fallbacks, honest speech, TTS channels.

A fake runner records every argv list; nothing here spawns ``navig``.
"""

from __future__ import annotations

import json
import urllib.error

import pytest

from navig_alexa.backend import Backend, CommandResult, failure_detail, one_line
from navig_alexa.config import Settings


class FakeRunner:
    """Answers the argv lists it is given, recording all of them."""

    def __init__(self, responses: dict[tuple[str, ...], CommandResult] | None = None) -> None:
        self.responses = dict(responses or {})
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv: list[str], timeout: float = 8.0) -> CommandResult:
        key = tuple(argv[1:])
        self.calls.append(key)
        return self.responses.get(key, CommandResult(ok=False, returncode=2, stderr="unexpected"))


def _backend(
    runner: FakeRunner,
    *,
    available: dict[str, bool] | None = None,
    settings: Settings | None = None,
) -> Backend:
    verbs = dict(available or {})
    return Backend(
        settings=settings or Settings(),
        runner=runner,
        availability=lambda verb: verbs.get(verb, False),
    )


def test_availability_is_probed_once_and_cached():
    runner = FakeRunner({("home", "--help"): CommandResult(ok=True)})
    backend = Backend(settings=Settings(), runner=runner)
    assert backend.available("home") is True
    assert backend.available("home") is True
    assert runner.calls == [("home", "--help")]


def test_a_missing_navig_binary_is_not_available():
    class Missing:
        def __call__(self, argv, timeout=8.0):
            return CommandResult(ok=False, returncode=127, missing=True)

    backend = Backend(settings=Settings(), runner=Missing())
    assert backend.available("home") is False


def test_device_on_calls_the_home_cli_with_one_device_argument():
    runner = FakeRunner(
        {("home", "on", "desk lamp", "--json"): CommandResult(ok=True, stdout='{"ok": true}')}
    )
    outcome = _backend(runner, available={"home": True}).device("on", "desk lamp")
    assert outcome.ok is True
    assert "desk lamp" in outcome.speech
    assert runner.calls == [("home", "on", "desk lamp", "--json")]


def test_the_whole_device_name_is_one_argument_even_with_spaces():
    runner = FakeRunner(
        {("home", "off", "living room floor lamp", "--json"): CommandResult(ok=True)}
    )
    _backend(runner, available={"home": True}).device("off", "living room floor lamp")
    assert runner.calls == [("home", "off", "living room floor lamp", "--json")]


def test_lights_are_the_fallback_when_home_is_not_installed():
    runner = FakeRunner(
        {("lights", "on", "desk lamp", "--json"): CommandResult(ok=True)}
    )
    outcome = _backend(runner, available={"lights": True}).device("on", "desk lamp")
    assert outcome.ok is True
    assert runner.calls == [("lights", "on", "desk lamp", "--json")]


def test_toggle_without_home_says_it_cannot_toggle_rather_than_guessing():
    runner = FakeRunner()
    outcome = _backend(runner, available={"lights": True}).device("toggle", "desk lamp")
    assert outcome.ok is False
    assert "can't toggle" in outcome.speech
    assert runner.calls == []


def test_a_failure_is_spoken_with_the_command_hint():
    runner = FakeRunner(
        {
            ("lights", "on", "desk lamp", "--json"): CommandResult(
                ok=False,
                returncode=1,
                stdout="✗ Home Assistant is not configured\n  set HA_URL and HA_TOKEN\n",
            )
        }
    )
    outcome = _backend(runner, available={"lights": True}).device("on", "desk lamp")
    assert outcome.ok is False
    assert outcome.speech.startswith("I couldn't turn on the desk lamp.")
    assert "Home Assistant is not configured" in outcome.speech
    assert "set HA_URL" in outcome.speech
    assert "✗" not in outcome.speech


def test_no_backend_at_all_is_actionable():
    outcome = _backend(FakeRunner()).device("on", "desk lamp")
    assert outcome.ok is False
    assert "navig-home" in outcome.speech
    assert "navig home add" in outcome.speech


def test_tv_on_checks_state_before_waking():
    runner = FakeRunner(
        {
            ("tv", "status", "--json"): CommandResult(
                ok=True, stdout=json.dumps({"tv": {"awake": False, "model": "AFTR"}})
            ),
            ("tv", "power", "--on", "--json"): CommandResult(ok=True),
        }
    )
    outcome = _backend(runner, available={"tv": True}).device("on", "television")
    assert outcome.ok is True
    assert runner.calls == [
        ("tv", "status", "--json"),
        ("tv", "power", "--on", "--json"),
    ]


def test_tv_off_does_not_toggle_an_unknown_state_on():
    runner = FakeRunner(
        {
            ("tv", "status", "--json"): CommandResult(
                ok=True, stdout=json.dumps({"tv": {"awake": False}})
            )
        }
    )
    outcome = _backend(runner, available={"tv": True}).device("off", "television")
    assert outcome.ok is True
    assert "already off" in outcome.speech
    assert ("tv", "power", "--json") not in runner.calls


def test_set_value_uses_home_semantics():
    runner = FakeRunner(
        {("home", "set", "desk lamp", "brightness=40", "--json"): CommandResult(ok=True)}
    )
    outcome = _backend(runner, available={"home": True}).set_value("desk lamp", "brightness=40")
    assert outcome.ok is True
    assert "40 percent" in outcome.speech


def test_set_value_falls_back_to_the_lights_argument_order():
    runner = FakeRunner(
        {("lights", "brightness", "40", "desk lamp", "--json"): CommandResult(ok=True)}
    )
    outcome = _backend(runner, available={"lights": True}).set_value("desk lamp", "brightness=40")
    assert outcome.ok is True
    assert runner.calls == [("lights", "brightness", "40", "desk lamp", "--json")]


def test_vacuum_finds_the_vacuum_in_the_inventory():
    runner = FakeRunner(
        {
            ("home", "list", "--json"): CommandResult(
                ok=True,
                stdout=json.dumps(
                    {"devices": [{"id": "vac-1", "kind": "light"}, {"id": "vac-9", "kind": "vacuum"}]}
                ),
            ),
            ("home", "vacuum", "vac-9", "start", "--json"): CommandResult(ok=True),
        }
    )
    outcome = _backend(runner, available={"home": True}).vacuum("start")
    assert outcome.ok is True
    assert ("home", "vacuum", "vac-9", "start", "--json") in runner.calls


def test_vacuum_without_inventory_is_honest():
    runner = FakeRunner(
        {("home", "list", "--json"): CommandResult(ok=True, stdout='{"devices": []}')}
    )
    outcome = _backend(runner, available={"home": True}).vacuum("start")
    assert outcome.ok is False
    assert "couldn't find a vacuum" in outcome.speech


def test_inventory_accepts_a_bare_list():
    runner = FakeRunner(
        {("home", "list", "--json"): CommandResult(ok=True, stdout='[{"id": "a", "kind": "light"}]')}
    )
    assert _backend(runner, available={"home": True}).inventory() == [
        {"id": "a", "kind": "light"}
    ]


def test_status_summarises_the_home_snapshot():
    payload = {
        "ok": True,
        "count": 2,
        "devices": [
            {"device": "desk", "kind": "light", "ok": True, "state": {"power": "on"}},
            {"device": "vac", "kind": "vacuum", "ok": False, "error": "offline"},
        ],
        "providers": [{"provider": "ha", "ready": True}, {"provider": "tuya", "ready": False}],
    }
    runner = FakeRunner({("home", "status", "--json"): CommandResult(ok=True, stdout=json.dumps(payload))})
    outcome = _backend(runner, available={"home": True}).status()
    assert outcome.ok is True
    assert "2 devices" in outcome.speech
    assert "1 responding" in outcome.speech
    assert "1 of 2 providers ready" in outcome.speech


def test_status_falls_back_to_lights_providers():
    runner = FakeRunner(
        {
            ("lights", "status", "--json"): CommandResult(
                ok=True, stdout='{"providers": {"lan": true, "cloud": false, "ha": false}}'
            )
        }
    )
    outcome = _backend(runner, available={"lights": True}).status()
    assert outcome.ok is True
    assert "Ready: lan." in outcome.speech


def test_status_with_no_backend_is_honest():
    outcome = _backend(FakeRunner()).status()
    assert outcome.ok is False
    assert "Install navig-home" in outcome.speech


def test_scan_summarises_hosts_and_candidates():
    payload = {
        "ok": True,
        "subnet": "192.0.2.0/24",
        "hosts": [{"ip": "192.0.2.10"}, {"ip": "192.0.2.11"}],
        "iot_candidates": 1,
    }
    runner = FakeRunner({("home", "scan", "--json"): CommandResult(ok=True, stdout=json.dumps(payload))})
    outcome = _backend(runner, available={"home": True}).ask("scan")
    assert outcome.ok is True
    assert "2 hosts" in outcome.speech
    assert "1 smart-home candidate" in outcome.speech


def test_ask_runs_only_the_whitelisted_action():
    runner = FakeRunner(
        {
            ("lights", "status", "--json"): CommandResult(
                ok=True, stdout='{"providers": {"lan": true}}'
            )
        }
    )
    outcome = _backend(runner, available={"lights": True}).ask("lights")
    assert outcome.ok is True
    refused = _backend(FakeRunner()).ask("rm -rf /")
    assert refused.ok is False
    assert "arbitrary commands" in refused.speech


def test_speak_requires_a_delivered_channel():
    runner = FakeRunner(
        {
            ("home", "speak", "hello", "--json"): CommandResult(
                ok=True, stdout=json.dumps({"ok": True, "delivered": [], "skipped": []})
            )
        }
    )
    outcome = _backend(runner, available={"home": True}).speak("hello")
    assert outcome.ok is False
    assert "didn't speak" in outcome.speech


def test_speak_reports_the_delivered_channel():
    runner = FakeRunner(
        {
            ("home", "speak", "hello", "--room", "Kitchen", "--json"): CommandResult(
                ok=True,
                stdout=json.dumps({"ok": True, "delivered": [{"channel": "ha_tts"}]}),
            )
        }
    )
    outcome = _backend(runner, available={"home": True}).speak("hello", "Kitchen")
    assert outcome.ok is True
    assert "Kitchen" in outcome.speech


def test_speak_without_any_backend_does_not_pretend(monkeypatch):
    outcome = _backend(FakeRunner()).speak("hello")
    assert outcome.ok is False
    assert "didn't speak" in outcome.speech
    assert "navig-home" in outcome.speech


def test_speak_falls_back_to_home_assistant_notify(monkeypatch):
    seen: dict = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=10):
        seen["url"] = request.full_url
        seen["body"] = json.loads(request.data.decode())
        seen["auth"] = request.get_header("Authorization")
        return Response()

    monkeypatch.setattr("navig_alexa.backend.urllib.request.urlopen", fake_urlopen)
    settings = Settings(ha_url="http://ha.local:8123", ha_token="TOKEN-SECRET")
    outcome = _backend(FakeRunner(), settings=settings).speak("Dinner is ready")
    assert outcome.ok is True
    assert outcome.detail == "HA notify.notify"
    assert seen["url"] == "http://ha.local:8123/api/services/notify/notify"
    assert seen["body"] == {"message": "Dinner is ready"}
    assert seen["auth"] == "Bearer TOKEN-SECRET"
    assert "TOKEN-SECRET" not in outcome.speech
    assert "TOKEN-SECRET" not in outcome.detail


def test_home_assistant_notify_is_reported_honestly_on_failure(monkeypatch):
    def fake_urlopen(request, timeout=10):
        raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, None)

    monkeypatch.setattr("navig_alexa.backend.urllib.request.urlopen", fake_urlopen)
    settings = Settings(ha_url="http://ha.local:8123", ha_token="SECRET")
    outcome = _backend(FakeRunner(), settings=settings).speak("hello")
    assert outcome.ok is False
    assert "Home Assistant" in outcome.speech
    assert "404" in outcome.detail
    assert "SECRET" not in outcome.detail


def test_failure_detail_prefers_structured_json():
    result = CommandResult(ok=False, returncode=1, stdout='{"ok": false, "error": "unknown device", "hint": "navig home list"}')
    assert failure_detail(result, "navig home") == "unknown device — navig home list"


def test_failure_detail_handles_a_missing_command():
    assert failure_detail(CommandResult(ok=False, missing=True), "navig home") == (
        "navig home is not installed."
    )


def test_one_line_collapses_output():
    assert one_line("  a\n b\t c  ") == "a b c"


def test_brief_is_honest_when_the_command_is_absent():
    outcome = _backend(FakeRunner()).brief()
    assert outcome.ok is False
    assert "isn't installed" in outcome.speech


def test_brief_returns_the_command_output_when_present():
    runner = FakeRunner(
        {("brief",): CommandResult(ok=True, stdout="Three meetings. One deploy.\n")}
    )
    outcome = _backend(runner, available={"brief": True}).brief()
    assert outcome.ok is True
    assert outcome.speech == "Three meetings. One deploy."


@pytest.mark.parametrize(
    "assignment",
    ["brightness=40", "temp=3000"],
)
def test_set_value_assignment_is_never_split(assignment):
    runner = FakeRunner(
        {("home", "set", "desk lamp", assignment, "--json"): CommandResult(ok=True)}
    )
    _backend(runner, available={"home": True}).set_value("desk lamp", assignment)
    assert runner.calls == [("home", "set", "desk lamp", assignment, "--json")]
