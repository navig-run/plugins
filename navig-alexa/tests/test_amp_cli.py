"""CLI surface for Alexa Media Player: login, devices, announce, routines, status, setup.

Every adapter call is faked; these tests assert the command shapes, the honest
per-device output, and that no password/OTP/cookie ever reaches stdout.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

import navig_alexa.commands.alexa as cli
from navig_alexa import amp
from navig_alexa.config import Settings

runner = CliRunner()
PASSWORD = "hunter2-not-a-real-password"


@pytest.fixture
def wired(monkeypatch, fake_backend):
    """Wire the CLI to fake settings/backend/probe; returns the promoted settings."""
    settings = Settings()
    backend = fake_backend()
    monkeypatch.setattr(cli, "_settings", lambda: settings)
    monkeypatch.setattr(cli, "_backend", lambda _settings: backend)
    monkeypatch.setattr(cli, "_probe", lambda host, port, timeout=0.6: {"kind": "down"})
    return settings


def _json_stdout(result) -> dict:
    return json.loads(result.stdout)


def _async(value):
    async def _call(*args, **kwargs):
        return value

    return _call


# ── login ────────────────────────────────────────────────────────────────────


def test_login_summarises_the_session_and_never_prints_the_password(monkeypatch, wired):
    captured: dict = {}

    async def fake_login(**kwargs):
        captured.update(kwargs)
        return amp.LoginResult(
            email="alice@example.com",
            domain="amazon.fr",
            alexapy_version="1.32.0",
            echo_count=3,
            smart_home_count=2,
        )

    monkeypatch.setattr(amp, "login_interactive", fake_login)
    monkeypatch.setattr(
        amp, "session_status", lambda: {"session_dir": "C:/Users/owner/.navig/alexa"}
    )
    monkeypatch.setenv("TEST_AMAZON_PASSWORD", PASSWORD)
    result = runner.invoke(
        cli.app,
        [
            "login",
            "--email",
            "alice@example.com",
            "--domain",
            "amazon.fr",
            "--password-env",
            "TEST_AMAZON_PASSWORD",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "a***@example.com" in result.output
    assert "alice@example.com" not in result.output
    assert PASSWORD not in result.output
    assert captured["email"] == "alice@example.com"
    assert captured["password"] == PASSWORD
    assert captured["domain"] == "amazon.fr"
    assert "Echo devices: 3" in result.output


def test_login_json_mode(monkeypatch, wired):
    async def fake_login(**kwargs):
        return amp.LoginResult(
            email="alice@example.com", domain="amazon.com", alexapy_version="1.32.0"
        )

    monkeypatch.setattr(amp, "login_interactive", fake_login)
    monkeypatch.setenv("TEST_AMAZON_PASSWORD", PASSWORD)
    result = runner.invoke(
        cli.app,
        ["login", "--email", "alice@example.com", "--password-env", "TEST_AMAZON_PASSWORD", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = _json_stdout(result)
    assert payload["ok"] is True
    assert payload["email"] == "a***@example.com"
    assert PASSWORD not in result.stdout


def test_login_refuses_an_empty_password_environment(monkeypatch, wired):
    monkeypatch.delenv("EMPTY_PASSWORD", raising=False)
    result = runner.invoke(cli.app, ["login", "--email", "alice@example.com", "--password-env", "EMPTY_PASSWORD"])
    assert result.exit_code == 1
    assert "is empty" in result.output


def test_login_prints_the_amazon_refusal_and_hint(monkeypatch, wired):
    async def fake_login(**kwargs):
        raise amp.AmpLoginFailed("Amazon refused the login.", "complete the 2FA prompt")

    monkeypatch.setattr(amp, "login_interactive", fake_login)
    monkeypatch.setenv("TEST_AMAZON_PASSWORD", PASSWORD)
    result = runner.invoke(
        cli.app,
        ["login", "--email", "alice@example.com", "--password-env", "TEST_AMAZON_PASSWORD"],
    )
    assert result.exit_code == 1
    assert "Amazon refused the login." in result.output
    assert "complete the 2FA prompt" in result.output
    assert PASSWORD not in result.output


def test_login_rejects_a_non_amazon_domain(monkeypatch, wired):
    monkeypatch.setenv("TEST_AMAZON_PASSWORD", PASSWORD)
    result = runner.invoke(
        cli.app,
        [
            "login",
            "--email",
            "alice@example.com",
            "--domain",
            "evil.example",
            "--password-env",
            "TEST_AMAZON_PASSWORD",
        ],
    )
    assert result.exit_code == 1
    assert "not an Amazon marketplace domain" in result.output


# ── devices ──────────────────────────────────────────────────────────────────


def _inventory() -> amp.DeviceInventory:
    return amp.DeviceInventory(
        echos=[
            amp.DeviceRow(
                name="Kitchen Echo",
                kind="echo",
                device_type="A3S5BH2HU6VAY",
                family="ECHO",
                online=True,
                identifier="SERIAL-KITCHEN",
                capabilities=("VOLUME_SETTING", "AUDIO_PLAYER"),
            ),
            amp.DeviceRow(
                name="Bedroom Dot",
                kind="echo",
                family="ECHO",
                online=False,
                identifier="SERIAL-BEDROOM",
            ),
        ],
        appliances=[
            amp.DeviceRow(
                name="Salon lamp",
                kind="appliance",
                device_type="LIGHT",
                online=True,
                identifier="appliance-1",
                detail="Govee H6159",
            )
        ],
        smart_home_error="",
    )


def _wire_session(monkeypatch, *, inventory=None, error: Exception | None = None):
    async def fake_open(domain=""):
        return object()

    async def fake_inventory(login):
        if error is not None:
            raise error
        return inventory

    async def fake_close(login):
        return None

    monkeypatch.setattr(amp, "open_session", fake_open)
    monkeypatch.setattr(amp, "fetch_inventory", fake_inventory)
    monkeypatch.setattr(amp, "aclose", fake_close)


def test_devices_json_lists_every_device(monkeypatch, wired):
    _wire_session(monkeypatch, inventory=_inventory())
    result = runner.invoke(cli.app, ["devices", "--json"])
    assert result.exit_code == 0, result.output
    payload = _json_stdout(result)
    assert payload["echo_count"] == 2
    assert payload["smart_home_count"] == 1
    assert [row["name"] for row in payload["echos"]] == ["Kitchen Echo", "Bedroom Dot"]
    assert payload["appliances"][0]["name"] == "Salon lamp"


def test_devices_table(monkeypatch, wired):
    _wire_session(monkeypatch, inventory=_inventory())
    result = runner.invoke(cli.app, ["devices"])
    assert result.exit_code == 0, result.output
    assert "Kitchen Echo" in result.output
    assert "Bedroom Dot" in result.output
    assert "Salon lamp" in result.output
    assert "Echo device(s)" in result.output


def test_devices_reports_the_login_requirement(monkeypatch, wired):
    _wire_session(
        monkeypatch,
        error=amp.AmpLoginRequired("No Amazon session is stored.", "run: navig alexa login"),
    )
    result = runner.invoke(cli.app, ["devices"])
    assert result.exit_code == 1
    assert "No Amazon session is stored." in result.output
    assert "navig alexa login" in result.output


def test_devices_reports_the_install_hint_literally(monkeypatch, wired):
    def missing(*, domain: str = "") -> None:
        raise amp.AmpUnavailable(
            "Alexa Media Player needs the optional alexapy package.",
            amp.INSTALL_HINT,
        )

    monkeypatch.setattr(amp, "open_session", missing)
    result = runner.invoke(cli.app, ["devices"])
    assert result.exit_code == 1
    assert "needs the optional alexapy package" in result.output
    assert 'navig-alexa[alexa]' in result.output
    assert 'pip install "navig-alexa[alexa]"' in result.output


def test_devices_warns_when_smart_home_cannot_be_listed(monkeypatch, wired):
    inventory = _inventory()
    inventory = amp.DeviceInventory(
        echos=inventory.echos,
        appliances=[],
        smart_home_error="this alexapy version returned no smart-home appliance list",
    )
    _wire_session(monkeypatch, inventory=inventory)
    result = runner.invoke(cli.app, ["devices"])
    assert result.exit_code == 0, result.output
    assert "smart-home appliance list" in result.output


# ── announce ─────────────────────────────────────────────────────────────────


def test_announce_reports_each_device_and_fails_when_one_did(monkeypatch, wired):
    async def fake_announce(login, **kwargs):
        return amp.AnnounceResult(
            message="Dinner is ready",
            method="announce",
            rows=[
                amp.AnnounceRow("Kitchen Echo", True),
                amp.AnnounceRow("Bedroom Dot", False, "speaker offline"),
            ],
        )

    monkeypatch.setattr(amp, "open_session", _async(object()))
    monkeypatch.setattr(amp, "announce", fake_announce)
    monkeypatch.setattr(amp, "aclose", _async(None))
    result = runner.invoke(cli.app, ["announce", "Dinner is ready", "--all"])
    assert result.exit_code == 1
    assert "Kitchen Echo — announcement sent" in result.output
    assert "Bedroom Dot — speaker offline" in result.output


def test_announce_json(monkeypatch, wired):
    async def fake_announce(login, **kwargs):
        return amp.AnnounceResult(
            message="Hi", method="tts", rows=[amp.AnnounceRow("Kitchen Echo", True)]
        )

    monkeypatch.setattr(amp, "open_session", _async(object()))
    monkeypatch.setattr(amp, "announce", fake_announce)
    monkeypatch.setattr(amp, "aclose", _async(None))
    result = runner.invoke(cli.app, ["announce", "Hi", "--device", "Kitchen Echo", "--method", "tts", "--json"])
    assert result.exit_code == 0, result.output
    payload = _json_stdout(result)
    assert payload["ok"] is True
    assert payload["method"] == "tts"
    assert payload["devices"] == [{"device": "Kitchen Echo", "ok": True, "error": ""}]


def test_announce_rejects_all_plus_device(monkeypatch, wired):
    result = runner.invoke(cli.app, ["announce", "Hi", "--all", "--device", "Kitchen Echo"])
    assert result.exit_code == 1
    assert "mutually exclusive" in result.output


def test_announce_surfaces_an_adapter_error(monkeypatch, wired):
    async def fake_open(domain=""):
        raise amp.AmpLoginRequired("No Amazon session is stored.", "run: navig alexa login")

    monkeypatch.setattr(amp, "open_session", fake_open)
    result = runner.invoke(cli.app, ["announce", "Hi", "--all"])
    assert result.exit_code == 1
    assert "navig alexa login" in result.output


# ── routines ─────────────────────────────────────────────────────────────────


def test_routines_table_and_json(monkeypatch, wired):
    routines = [
        amp.RoutineRow(name="Good morning", utterance="good morning", trigger="Alexa.Routine.Trigger"),
        amp.RoutineRow(name="Lights at sunset", trigger="Schedule.Trigger"),
    ]

    async def fake_routines(login):
        return routines

    monkeypatch.setattr(amp, "open_session", _async(object()))
    monkeypatch.setattr(amp, "fetch_routines", fake_routines)
    monkeypatch.setattr(amp, "aclose", _async(None))
    table = runner.invoke(cli.app, ["routines"])
    assert table.exit_code == 0, table.output
    assert "Good morning" in table.output
    assert "no voice trigger" in table.output
    payload = _json_stdout(runner.invoke(cli.app, ["routines", "--json"]))
    assert payload["count"] == 2
    assert payload["routines"][0]["name"] == "Good morning"


def test_routine_success_and_unsupported(monkeypatch, wired):
    async def fake_run(login, name):
        if name == "Lights at sunset":
            raise amp.AmpUnsupported(
                "Routine 'Lights at sunset' has no voice phrase (Schedule.Trigger).",
                "alexapy can only start utterance-triggered routines",
            )
        return amp.RoutineRun(name="Good morning", utterance="good morning")

    monkeypatch.setattr(amp, "open_session", _async(object()))
    monkeypatch.setattr(amp, "run_routine", fake_run)
    monkeypatch.setattr(amp, "aclose", _async(None))
    ok = runner.invoke(cli.app, ["routine", "Good morning"])
    assert ok.exit_code == 0, ok.output
    assert "Good morning" in ok.output
    refused = runner.invoke(cli.app, ["routine", "Lights at sunset"])
    assert refused.exit_code == 1
    assert "no voice phrase" in refused.output
    assert "utterance-triggered" in refused.output


# ── status and setup ─────────────────────────────────────────────────────────


def _amp_status(*, installed=True, logged_in=True, email="a***@example.com"):
    return {
        "alexapy_installed": installed,
        "alexapy_version": "1.32.0" if installed else None,
        "logged_in": logged_in,
        "emails": [email] if logged_in else [],
        "session_files": 2 if logged_in else 0,
        "domain": "amazon.fr" if logged_in else None,
        "last_login_at": "2026-10-21T20:00:00+00:00" if logged_in else None,
        "last_verified_at": "2026-10-21T20:01:00+00:00" if logged_in else None,
        "device_count": 4 if logged_in else None,
        "echo_count": 2 if logged_in else None,
        "smart_home_count": 2 if logged_in else None,
        "session_dir": "C:/Users/owner/.navig/alexa",
        "note": "Session stored on disk." if logged_in else "Nobody is logged in.",
    }


def test_status_reports_the_alexa_media_session(monkeypatch, wired):
    monkeypatch.setattr(amp, "session_status", lambda: _amp_status())
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "Alexa Media Player" in result.output
    assert "session stored" in result.output
    payload = _json_stdout(runner.invoke(cli.app, ["status", "--json"]))
    assert payload["alexa_media"]["logged_in"] is True
    assert payload["alexa_media"]["echo_count"] == 2
    assert "alice@example.com" not in result.stdout


def test_status_reports_alexapy_missing(monkeypatch, wired):
    monkeypatch.setattr(amp, "session_status", lambda: _amp_status(installed=False, logged_in=False))
    result = runner.invoke(cli.app, ["status"])
    assert result.exit_code == 0, result.output
    assert "alexapy missing" in result.output
    assert "navig-alexa[alexa]" in result.output


def test_setup_includes_the_alexa_media_player_risk(monkeypatch, wired):
    result = runner.invoke(cli.app, ["setup"])
    assert result.exit_code == 0, result.output
    assert "Alexa Media Player" in result.output
    assert "ACCOUNT-RISK" in result.output
    assert "alexapy" in result.output
    payload = _json_stdout(runner.invoke(cli.app, ["setup", "--json"]))
    media = [step for step in payload["steps"] if "Media Player" in step["title"]]
    assert media, payload["steps"]
    assert media[0]["warning"]
    assert any("alexa login" in command for command in media[0]["commands"])
