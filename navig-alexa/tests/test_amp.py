"""Alexa Media Player adapter: mocked alexapy, zero network, zero credentials.

A fake ``alexapy`` module is injected through the adapter's lazy-import seam, so the
login state machine, device normalisation, per-device announcements and the honest
routine limitations are all exercised without Amazon, aiohttp or an account.
"""

from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path
from typing import Any

import pytest

from navig_alexa import amp

EMAIL = "alice@example.com"
PASSWORD = "hunter2-not-a-real-password"
OTP = "123456"


# ── the fake alexapy surface ───────────────────────────────────────────────────


class FakeLogin:
    """Mimics the alexapy 1.28–1.32 ``AlexaLogin`` surface this adapter uses."""

    script: list[dict[str, Any]] = []
    cookie_present = True
    instances: list["FakeLogin"] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.email = kwargs.get("email", "")
        self.url = kwargs.get("url", "amazon.com")
        self.status: dict[str, Any] = {}
        self.login_calls: list[dict[str, Any]] = []
        self.closed = False
        self._cursor = 0
        FakeLogin.instances.append(self)

    async def load_cookie(self) -> dict[str, str]:
        return {"session-id": "fake-session"} if FakeLogin.cookie_present else {}

    async def login(self, cookies: dict[str, str] | None = None, data: dict[str, str] | None = None) -> None:
        self.login_calls.append(dict(data or {}))
        index = self._cursor if self._cursor < len(FakeLogin.script) else len(FakeLogin.script) - 1
        self.status = dict(FakeLogin.script[index]) if FakeLogin.script else {"login_successful": True}
        self._cursor += 1
        if self.status.get("login_successful"):
            output = self.kwargs["outputpath"]
            path = output(f".storage/alexa_media.{self.email}.cookies")
            Path(path).write_text("FAKE-COOKIE-CONTENT", encoding="utf-8")

    async def close(self) -> None:
        self.closed = True


class FakeAlexaAPI:
    """Mimics the static/instance ``AlexaAPI`` methods the adapter calls."""

    devices: Any = []
    network_payload: Any = None
    network_error: Exception | None = None
    automations: Any = []
    fail_announce_for: set[str] = set()
    calls: list[tuple[Any, ...]] = []

    def __init__(self, device: Any, login: FakeLogin) -> None:
        self.device = device
        self.login = login

    @staticmethod
    async def get_devices(login: FakeLogin) -> Any:
        FakeAlexaAPI.calls.append(("get_devices",))
        return FakeAlexaAPI.devices

    @staticmethod
    async def get_network_details(login: FakeLogin) -> Any:
        FakeAlexaAPI.calls.append(("get_network_details",))
        if FakeAlexaAPI.network_error is not None:
            raise FakeAlexaAPI.network_error
        return FakeAlexaAPI.network_payload

    @staticmethod
    async def get_automations(login: FakeLogin) -> Any:
        FakeAlexaAPI.calls.append(("get_automations",))
        return FakeAlexaAPI.automations

    async def send_announcement(self, message: str, **kwargs: Any) -> None:
        targets = kwargs.get("targets") or []
        FakeAlexaAPI.calls.append(
            ("send_announcement", targets[0] if targets else "", message, kwargs.get("queue_delay"))
        )
        FakeAlexaAPI.calls.append(("locale", self.device._locale))
        if targets and targets[0] in FakeAlexaAPI.fail_announce_for:
            raise RuntimeError("speaker offline token=SECRET-TOKEN-123")

    async def send_tts(self, message: str, **kwargs: Any) -> None:
        targets = kwargs.get("targets") or []
        FakeAlexaAPI.calls.append(
            ("send_tts", targets[0] if targets else "", message, kwargs.get("queue_delay"))
        )

    async def run_routine(self, utterance: str, **kwargs: Any) -> None:
        FakeAlexaAPI.calls.append(("run_routine", utterance, self.device.device_serial_number))


ECHO_DEVICES = [
    {
        "accountName": "Kitchen Echo",
        "serialNumber": "SERIAL-KITCHEN",
        "deviceFamily": "ECHO",
        "deviceType": "A3S5BH2HU6VAY",
        "online": True,
        "capabilities": ["VOLUME_SETTING", "AUDIO_PLAYER"],
    },
    {
        "accountName": "Bedroom Dot",
        "serialNumber": "SERIAL-BEDROOM",
        "deviceFamily": "ECHO",
        "deviceType": "A32DOYMUN6DTXA",
        "online": False,
        "capabilities": ["VOLUME_SETTING"],
    },
]

SMART_HOME_NETWORK = {
    "networkDetail": {
        "devices": [
            {
                "friendlyName": "Salon lamp",
                "applianceId": "appliance-1",
                "applianceTypes": ["LIGHT"],
                "isEnabled": True,
                "manufacturerName": "Govee",
                "modelName": "H6159",
            },
            {
                "friendlyName": "Robot vacuum",
                "entityId": "entity-vac",
                "applianceType": "VACUUM",
                "isEnabled": False,
            },
            {"friendlyName": "Kitchen Echo", "deviceSerialNumber": "SERIAL-KITCHEN"},
        ]
    }
}

AUTOMATIONS = [
    {
        "automationId": "amzn1.alexa.automation.morning",
        "name": "Good morning",
        "status": "ENABLED",
        "triggers": [
            {"type": "Alexa.Routine.Trigger", "payload": {"utterance": "good morning"}}
        ],
    },
    {
        "automationId": "amzn1.alexa.automation.sunset",
        "name": "Lights at sunset",
        "status": "ENABLED",
        "triggers": [{"type": "Schedule.Trigger", "payload": {"recurrence": "daily"}}],
    },
]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """A clean fake alexapy + a private session dir, reset for every test."""
    session = tmp_path / "alexa"
    monkeypatch.setattr(amp, "session_dir", lambda: session)
    FakeLogin.script = [{"login_successful": True}]
    FakeLogin.cookie_present = True
    FakeLogin.instances = []
    FakeAlexaAPI.devices = list(ECHO_DEVICES)
    FakeAlexaAPI.network_payload = SMART_HOME_NETWORK
    FakeAlexaAPI.network_error = None
    FakeAlexaAPI.automations = [dict(item) for item in AUTOMATIONS]
    FakeAlexaAPI.fail_announce_for = set()
    FakeAlexaAPI.calls = []
    module = types.SimpleNamespace(
        AlexaLogin=FakeLogin,
        AlexaAPI=FakeAlexaAPI,
        __version__="1.32.0",
    )
    monkeypatch.setattr(amp, "load_alexapy", lambda: module)
    return types.SimpleNamespace(
        session=session,
        module=module,
        login=FakeLogin,
        api=FakeAlexaAPI,
    )


class Prompter:
    def __init__(self, answers: list[str]) -> None:
        self.answers = list(answers)
        self.prompts: list[tuple[str, bool]] = []

    def __call__(self, message: str, secret: bool = False) -> str:
        self.prompts.append((message, secret))
        return self.answers.pop(0)


class Notes:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def __call__(self, message: str) -> None:
        self.messages.append(message)


def _login_interactive(env: Any, prompt: Prompter, notes: Notes) -> amp.LoginResult:
    return asyncio.run(
        amp.login_interactive(
            email=EMAIL,
            password=PASSWORD,
            domain="amazon.fr",
            ask=prompt,
            note=notes,
        )
    )


def _no_secret(text: str) -> None:
    assert PASSWORD not in text
    assert "FAKE-COOKIE-CONTENT" not in text
    assert "SECRET-TOKEN-123" not in text


# ── import / helper behaviour ─────────────────────────────────────────────────


def test_missing_alexapy_raises_with_the_exact_install_hint(monkeypatch):
    def boom(name: str) -> Any:
        raise ImportError("No module named 'alexapy'")

    monkeypatch.setattr(amp.importlib, "import_module", boom)
    with pytest.raises(amp.AmpUnavailable) as excinfo:
        amp.load_alexapy()
    assert 'navig-alexa[alexa]' in excinfo.value.hint


@pytest.mark.parametrize(
    ("domain", "expected"),
    [
        ("amazon.com", "amazon.com"),
        ("AMAZON.FR", "amazon.fr"),
        ("amazon.co.uk", "amazon.co.uk"),
        ("", "amazon.com"),
    ],
)
def test_amazon_domains_are_validated(domain, expected):
    assert amp.validate_domain(domain) == expected


@pytest.mark.parametrize("domain", ["evil.com", "amazon.com/../x", "https://amazon.fr", "amazon"])
def test_non_amazon_domains_are_rejected(domain):
    with pytest.raises(amp.AmpError):
        amp.validate_domain(domain)


def test_amazon_domains_map_to_the_right_announcement_locale():
    assert amp.locale_for_domain("amazon.fr") == "fr-FR"
    assert amp.locale_for_domain("amazon.co.uk") == "en-GB"
    assert amp.locale_for_domain("amazon.com") == "en-US"
    assert amp.locale_for_domain("something-else") == "en-US"


def test_masked_email_keeps_the_domain_but_not_the_local_part():
    assert amp.masked_email("alice@example.com") == "a***@example.com"
    assert "alice" not in amp.masked_email("alice@example.com")


def test_sanitize_error_masks_emails_and_secret_pairs():
    text = amp.sanitize_error("failed for alice@example.com password=hunter2 token: abc123")
    assert "alice@example.com" not in text
    assert "hunter2" not in text
    assert "abc123" not in text
    assert "<email>" in text


# ── interactive login ─────────────────────────────────────────────────────────


def test_login_completes_two_factor_and_stores_a_private_session(env):
    env.login.script = [{"securitycode_required": True}, {"login_successful": True}]
    prompt = Prompter([OTP])
    notes = Notes()

    result = _login_interactive(env, prompt, notes)

    assert result.email == EMAIL
    assert result.domain == "amazon.fr"
    assert result.echo_count == 2
    assert result.smart_home_count == 2
    login = env.login.instances[-1]
    assert login.login_calls[0] == {}
    assert login.login_calls[1] == {"securitycode": OTP}
    assert any("Two-factor" in message for message, _ in prompt.prompts)
    assert login.closed is True
    cookie = env.session / ".storage" / f"alexa_media.{EMAIL}.cookies"
    assert cookie.exists()
    state = json.loads((env.session / "state.json").read_text(encoding="utf-8"))
    assert state["email"] == EMAIL
    assert state["amazon_domain"] == "amazon.fr"
    assert "last_login_at" in state
    dumped = json.dumps(state)
    assert PASSWORD not in dumped
    assert OTP not in dumped
    _no_secret(dumped)


def test_login_walks_the_captcha_path(env):
    env.login.script = [
        {"captcha_required": True, "captcha_image_url": "https://example.invalid/captcha.png"},
        {"login_successful": True},
    ]
    prompt = Prompter(["abcd"])
    notes = Notes()

    _login_interactive(env, prompt, notes)

    assert any("https://example.invalid/captcha.png" in message for message in notes.messages)
    assert env.login.instances[-1].login_calls[1] == {"captcha": "abcd"}


def test_login_walks_the_claim_picker_and_otp_select(env):
    env.login.script = [
        {"claimspicker_required": True, "claimspicker_message": "0: SMS  1: Authenticator"},
        {"authselect_required": True, "authselect_message": "0: phone"},
        {"login_successful": True},
    ]
    prompt = Prompter(["1", "0"])
    notes = Notes()

    _login_interactive(env, prompt, notes)

    calls = env.login.instances[-1].login_calls
    assert calls[1] == {"claimsoption": "1"}
    assert calls[2] == {"authselectoption": "0"}
    assert any("SMS" in message for message in notes.messages)


def test_login_failure_is_honest_and_masks_the_email(env):
    env.login.script = [
        {"login_failed": "login_failed", "error_message": "bad password for alice@example.com"}
    ]
    with pytest.raises(amp.AmpLoginFailed) as excinfo:
        _login_interactive(env, Prompter([]), Notes())
    message = str(excinfo.value)
    assert "alice@example.com" not in message
    assert "<email>" in message
    assert env.login.instances[-1].closed is True


def test_login_without_a_password_is_refused_before_any_network(env):
    with pytest.raises(amp.AmpLoginFailed):
        asyncio.run(
            amp.login_interactive(
                email=EMAIL,
                password="",
                ask=Prompter([]),
                note=Notes(),
            )
        )


def test_the_totp_secret_maps_to_the_installed_alexapy_keyword():
    class OldLogin:
        def __init__(self, url, email, password, outputpath, otp=""):
            self.otp = otp

    class NewLogin:
        def __init__(self, url, email, password, outputpath, otp_secret=""):
            self.otp_secret = otp_secret

    old = amp._create_login(
        types.SimpleNamespace(AlexaLogin=OldLogin),
        email=EMAIL,
        password=PASSWORD,
        domain="amazon.com",
        otp_secret="TOTP-SECRET",
    )
    new = amp._create_login(
        types.SimpleNamespace(AlexaLogin=NewLogin),
        email=EMAIL,
        password=PASSWORD,
        domain="amazon.com",
        otp_secret="TOTP-SECRET",
    )
    assert old.otp == "TOTP-SECRET"
    assert new.otp_secret == "TOTP-SECRET"


# ── stored-session path ───────────────────────────────────────────────────────


def test_open_session_without_a_stored_session_points_at_login(env):
    with pytest.raises(amp.AmpLoginRequired) as excinfo:
        asyncio.run(amp.open_session())
    assert "navig alexa login" in excinfo.value.hint


def test_open_session_reports_an_expired_session(env):
    (env.session / ".storage").mkdir(parents=True)
    (env.session / ".storage" / f"alexa_media.{EMAIL}.cookies").write_text("stale", encoding="utf-8")
    amp.save_state({"email": EMAIL, "amazon_domain": "amazon.com"})
    env.login.script = [{"login_failed": "expired"}]

    with pytest.raises(amp.AmpLoginRequired) as excinfo:
        asyncio.run(amp.open_session())
    assert "expired" in str(excinfo.value).lower()
    assert "navig alexa login" in excinfo.value.hint
    assert env.login.instances[-1].closed is True


def test_open_session_returns_a_logged_in_login(env):
    (env.session / ".storage").mkdir(parents=True)
    (env.session / ".storage" / f"alexa_media.{EMAIL}.cookies").write_text("cookie", encoding="utf-8")
    amp.save_state({"email": EMAIL, "amazon_domain": "amazon.com"})
    env.login.script = [{"login_successful": True}]

    login = asyncio.run(amp.open_session())
    assert login.status["login_successful"] is True
    assert env.login.instances[-1].closed is False


# ── device inventory ─────────────────────────────────────────────────────────


def test_inventory_normalises_echoes_and_smart_home_appliances(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    inventory = asyncio.run(amp.fetch_inventory(login))

    assert [row.name for row in inventory.echos] == ["Kitchen Echo", "Bedroom Dot"]
    assert inventory.echos[0].online is True
    assert inventory.echos[0].family == "ECHO"
    assert "VOLUME_SETTING" in inventory.echos[0].capabilities
    assert [row.name for row in inventory.appliances] == ["Robot vacuum", "Salon lamp"]
    lamp = next(row for row in inventory.appliances if row.name == "Salon lamp")
    assert lamp.device_type == "LIGHT"
    assert lamp.online is True
    assert lamp.detail == "Govee H6159"
    assert inventory.smart_home_error == ""
    assert inventory.total == 4


def test_inventory_reports_smart_home_limitations_but_still_lists_echoes(env):
    env.api.network_payload = None
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")

    inventory = asyncio.run(amp.fetch_inventory(login, persist=False))

    assert len(inventory.echos) == 2
    assert inventory.appliances == []
    assert "no smart-home appliance list" in inventory.smart_home_error


def test_inventory_persists_counts_without_secrets(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    asyncio.run(amp.fetch_inventory(login))
    state = json.loads((env.session / "state.json").read_text(encoding="utf-8"))
    assert state["echo_count"] == 2
    assert state["smart_home_count"] == 2
    assert state["device_count"] == 4
    assert "last_verified_at" in state
    assert PASSWORD not in json.dumps(state)


# ── announce ─────────────────────────────────────────────────────────────────


def _inventory(env: Any) -> amp.DeviceInventory:
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    return asyncio.run(amp.fetch_inventory(login, persist=False))


def test_announce_all_speaks_to_every_online_echo(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    inventory = asyncio.run(amp.fetch_inventory(login, persist=False))

    result = asyncio.run(
        amp.announce(login, message="Dinner is ready", all_devices=True, inventory=inventory)
    )

    assert result.ok is True
    assert [row.device for row in result.rows] == ["Kitchen Echo"]  # online only
    assert result.method == "announce"
    assert ("send_announcement", "SERIAL-KITCHEN", "Dinner is ready", 0) in env.api.calls
    assert all(call[-1] == 0 for call in env.api.calls if call[0] == "send_announcement")


def test_announce_reports_a_failed_speaker_without_hiding_the_others(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    inventory = asyncio.run(amp.fetch_inventory(login, persist=False))
    env.api.fail_announce_for = {"SERIAL-KITCHEN"}

    result = asyncio.run(
        amp.announce(
            login,
            message="Hello",
            devices=["Kitchen Echo", "Bedroom Dot"],
            inventory=inventory,
        )
    )

    assert result.ok is False
    assert [row.ok for row in result.rows] == [False, True]
    assert "SECRET-TOKEN-123" not in json.dumps(result.as_dict())
    assert "<redacted>" in result.rows[0].error


def test_announce_uses_the_marketplace_locale(env):
    login = FakeLogin(email=EMAIL, url="amazon.fr", outputpath=lambda _: "")
    inventory = asyncio.run(amp.fetch_inventory(login, persist=False))

    asyncio.run(amp.announce(login, message="Bonjour", all_devices=True, inventory=inventory))

    assert ("locale", "fr-FR") in env.api.calls


def test_announce_tts_uses_the_tts_endpoint(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    inventory = asyncio.run(amp.fetch_inventory(login, persist=False))

    asyncio.run(
        amp.announce(login, message="Hi", devices=["Kitchen Echo"], method="tts", inventory=inventory)
    )

    assert ("send_tts", "SERIAL-KITCHEN", "Hi", 0) in env.api.calls


def test_announce_defaults_to_one_online_echo(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    inventory = asyncio.run(amp.fetch_inventory(login, persist=False))

    result = asyncio.run(amp.announce(login, message="Hi", inventory=inventory))

    assert [row.device for row in result.rows] == ["Kitchen Echo"]


def test_announce_rejects_an_empty_or_oversized_message(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    with pytest.raises(amp.AmpError):
        asyncio.run(amp.announce(login, message="   ", inventory=_inventory(env)))
    with pytest.raises(amp.AmpError):
        asyncio.run(amp.announce(login, message="x" * 900, inventory=_inventory(env)))


def test_announce_rejects_an_unknown_method(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    with pytest.raises(amp.AmpError):
        asyncio.run(amp.announce(login, message="Hi", method="yell", inventory=_inventory(env)))


def test_target_resolution_matches_names_serials_and_rejects_ambiguity(env):
    echos = amp.normalize_echo_devices(ECHO_DEVICES)
    assert [row.name for row in amp.resolve_targets(echos, ["kitchen echo"])] == ["Kitchen Echo"]
    assert [row.name for row in amp.resolve_targets(echos, ["SERIAL-BEDROOM"])] == ["Bedroom Dot"]
    with pytest.raises(amp.AmpError) as excinfo:
        amp.resolve_targets(echos, ["e"])
    assert "matches 2" in str(excinfo.value)
    with pytest.raises(amp.AmpError) as excinfo:
        amp.resolve_targets(echos, ["attic"])
    assert "available" in excinfo.value.hint


# ── routines ─────────────────────────────────────────────────────────────────


def test_routines_are_normalised_with_trigger_and_voice_phrase(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    routines = asyncio.run(amp.fetch_routines(login))

    by_name = {row.name: row for row in routines}
    assert by_name["Good morning"].utterance == "good morning"
    assert by_name["Good morning"].trigger == "Alexa.Routine.Trigger"
    assert by_name["Good morning"].enabled is True
    assert by_name["Lights at sunset"].utterance == ""
    assert by_name["Lights at sunset"].trigger == "Schedule.Trigger"


def test_routine_runs_by_name_through_the_utterance(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    result = asyncio.run(amp.run_routine(login, "Good morning"))

    assert result.name == "Good morning"
    assert ("run_routine", "good morning", "SERIAL-KITCHEN") in env.api.calls


def test_routine_runs_by_voice_phrase(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    result = asyncio.run(amp.run_routine(login, "good morning"))
    assert result.name == "Good morning"


def test_a_schedule_only_routine_is_refused_honestly(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    with pytest.raises(amp.AmpUnsupported) as excinfo:
        asyncio.run(amp.run_routine(login, "Lights at sunset"))
    assert "no voice phrase" in str(excinfo.value)
    assert "Alexa app" in excinfo.value.hint


def test_an_unknown_routine_lists_what_exists(env):
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    with pytest.raises(amp.AmpError) as excinfo:
        asyncio.run(amp.run_routine(login, "night mode"))
    assert "available" in excinfo.value.hint
    assert "Good morning" in excinfo.value.hint


def test_routines_unsupported_when_alexapy_returns_nothing(env):
    env.api.automations = None
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    with pytest.raises(amp.AmpUnsupported):
        asyncio.run(amp.fetch_routines(login))


def test_routines_unsupported_when_the_version_has_no_api(env):
    del env.module.AlexaAPI.get_automations
    login = FakeLogin(email=EMAIL, url="amazon.com", outputpath=lambda _: "")
    with pytest.raises(amp.AmpUnsupported) as excinfo:
        asyncio.run(amp.fetch_routines(login))
    assert "does not expose" in str(excinfo.value)


def test_automation_payload_can_be_a_wrapped_dict(env):
    env.api.automations = {"automations": [dict(AUTOMATIONS[0])]}
    rows = amp.normalize_routines(env.api.automations)
    assert [row.name for row in rows] == ["Good morning"]


# ── offline status ───────────────────────────────────────────────────────────


def test_session_status_reports_the_stored_session_without_secrets(env, monkeypatch):
    monkeypatch.setattr(amp, "alexapy_version", lambda: "1.32.0")
    amp.save_state(
        {
            "email": EMAIL,
            "amazon_domain": "amazon.fr",
            "last_login_at": "2026-10-21T20:00:00+00:00",
            "last_verified_at": "2026-10-21T20:01:00+00:00",
            "device_count": 4,
            "echo_count": 2,
            "smart_home_count": 2,
        }
    )
    (env.session / ".storage").mkdir(parents=True)
    (env.session / ".storage" / f"alexa_media.{EMAIL}.cookies").write_text("cookie", encoding="utf-8")

    status = amp.session_status()

    assert status["alexapy_installed"] is True
    assert status["logged_in"] is True
    assert status["emails"] == ["a***@example.com"]
    assert status["echo_count"] == 2
    assert status["device_count"] == 4
    serialized = json.dumps(status)
    assert EMAIL not in serialized
    assert "cookie" not in serialized


def test_session_status_when_nothing_is_stored(env, monkeypatch):
    monkeypatch.setattr(amp, "alexapy_version", lambda: None)
    status = amp.session_status()
    assert status["alexapy_installed"] is False
    assert status["logged_in"] is False
    assert status["emails"] == []
    assert "Nobody is logged in" in status["note"]


def test_stored_session_is_none_without_files(env):
    assert amp.stored_session() is None
