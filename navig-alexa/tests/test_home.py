"""What a smart home asks of Alexa: words, volume, player, switches, tokens — no network."""

from __future__ import annotations

import asyncio
import json
import types

import pytest
from typer.testing import CliRunner

from navig_alexa import amp, home
from navig_alexa.commands import amp as cli

SIGNED_IN = types.SimpleNamespace(url="amazon.fr", email="a@example.com")


@pytest.fixture
def alexa(monkeypatch):
    """A fake AlexaAPI: records calls, answers from ``answers``."""
    calls: list[tuple] = []
    answers: dict = {"get_state": {"playerInfo": {
        "state": "PLAYING", "volume": {"volume": 40}, "infoText": {"title": "Song"}}}}

    def answer(name, *args):
        calls.append((name, *args))
        found = answers.get(name)
        if isinstance(found, Exception):
            raise found
        return found

    class Api:
        def __init__(self, device, login):
            self.serial = device.device_serial_number

        @staticmethod
        async def get_devices(login):
            return [{"accountName": "Kitchen", "serialNumber": "S1", "deviceFamily": "ECHO",
                     "online": answers.get("online", True)}]

        async def run_custom(self, text):
            return answer("run_custom", self.serial, text)

        async def set_volume(self, level, queue_delay):
            return answer("set_volume", level)

        async def pause(self):
            return answer("pause")

        async def get_state(self):
            return answer("get_state")

        async def get_wifi_details(self):
            return answer("get_wifi_details")

        @staticmethod
        async def get_devices_gql(login):
            return ["endpoint"]

        @staticmethod
        async def set_light_state_gql(login, entity, on, endpoints, brightness):
            return answer("gql", entity, on, brightness)

        @staticmethod
        async def set_light_state(login, entity, on, brightness):
            return answer("phoenix", entity, on, brightness)

    monkeypatch.setattr(amp, "load_alexapy", lambda: types.SimpleNamespace(AlexaAPI=Api))
    return types.SimpleNamespace(calls=calls, answers=answers)


def test_words_reach_an_echo(alexa):
    assert asyncio.run(home.tell(SIGNED_IN, "  démarre   l'aspirateur ")) == "Kitchen"
    assert alexa.calls == [("run_custom", "S1", "démarre l'aspirateur")]


@pytest.mark.parametrize("text", ["", "   ", "x" * (amp.ANNOUNCE_MAX_CHARS + 1)])
def test_an_empty_or_endless_command_is_refused(alexa, text):
    with pytest.raises(amp.AmpError):
        asyncio.run(home.tell(SIGNED_IN, text))
    assert alexa.calls == []


def test_an_error_from_amazon_is_one_sentence(alexa):
    alexa.answers["run_custom"] = RuntimeError("boom")
    with pytest.raises(amp.AmpError, match="did not take the command"):
        asyncio.run(home.tell(SIGNED_IN, "hello"))


def test_volume_stays_between_silent_and_full(alexa):
    asyncio.run(home.set_volume(SIGNED_IN, 3))
    assert alexa.calls == [("set_volume", 1.0)]


def test_the_player_is_read(alexa):
    assert asyncio.run(home.player(SIGNED_IN, "S1")) == home.Player(True, True, 0.4, "Song")
    asyncio.run(home.media(SIGNED_IN, "pause"))
    with pytest.raises(amp.AmpError, match="dance"):
        asyncio.run(home.media(SIGNED_IN, "dance"))


def test_the_network_address_is_optional(alexa):
    row = amp.DeviceRow(name="Kitchen", kind="echo", identifier="S1")
    alexa.answers["get_wifi_details"] = {"macAddress": "02:00:00:00:00:01"}
    assert asyncio.run(home.echo_mac(SIGNED_IN, row)) == "02:00:00:00:00:01"
    alexa.answers["get_wifi_details"] = RuntimeError("no")
    assert asyncio.run(home.echo_mac(SIGNED_IN, row)) == ""


def test_a_switch_needs_amazons_confirmation(alexa):
    alexa.answers["gql"] = True
    asyncio.run(home.switch(SIGNED_IN, "lamp", True, 40))
    assert alexa.calls == [("gql", "lamp", True, 40)]
    alexa.answers.update(gql=None, phoenix={"controlResponses": [{"code": "SUCCESS"}]})
    asyncio.run(home.switch(SIGNED_IN, "lamp", False))
    alexa.answers["phoenix"] = {"controlResponses": []}
    with pytest.raises(amp.AmpError, match="could not switch"):
        asyncio.run(home.switch(SIGNED_IN, "lamp", True))


def test_a_vacuum_is_told_in_the_accounts_language():
    assert home.vacuum_words("start", "Robbie", "amazon.fr") == "démarre Robbie"
    assert home.vacuum_words("start", "Robbie", "amazon.com") == "start Robbie"
    assert home.vacuum_words("sing", "Robbie", "amazon.com") == ""
    actions = set(home.VACUUM_WORDS["en"])
    assert all(set(words) == actions for words in home.VACUUM_WORDS.values())


def test_the_stored_token_goes_only_to_its_own_account(vault):
    signed_in = types.SimpleNamespace(email="a@example.com", access_token="a", refresh_token="r",
                                      expires_in=9, mac_dms={"k": "v"}, uuid="u")
    assert home.save_tokens(signed_in)
    mine, other = types.SimpleNamespace(), types.SimpleNamespace()
    amp._give_tokens(mine, "a@example.com")
    amp._give_tokens(other, "b@example.com")
    assert vars(mine) == {key: value for key, value in vars(signed_in).items() if key != "email"}
    assert vars(other) == {}


def test_a_sign_in_without_a_token_stores_nothing(vault):
    assert not home.save_tokens(types.SimpleNamespace(email="a@example.com"))
    assert vault.kept == {}


def test_tell_on_the_command_line(alexa, monkeypatch):
    monkeypatch.setattr(home, "run", lambda action: asyncio.run(action(SIGNED_IN)))
    result = CliRunner().invoke(_app(), ["tell", "start the vacuum", "--json"])
    assert json.loads(result.output) == {"ok": True, "device": "Kitchen",
                                         "text": "start the vacuum"}


def _app():
    import typer  # noqa: PLC0415

    app = typer.Typer()
    app.command("tell")(cli.tell_command)
    app.command("login")(cli.login_command)
    return app


# ── signing in on Amazon's page ──────────────────────────────────────────


@pytest.fixture
def page(monkeypatch, tmp_path):
    """The sign-in page's proxy, with Amazon's part played by ``finish``."""
    aiohttp = pytest.importorskip("aiohttp")
    proxies = pytest.importorskip("alexapy.alexaproxy")
    login = types.SimpleNamespace(status={}, authorization_code=None, email="a@example.com",
                                  accepted=True, closed=False)

    async def test_loggedin():
        login.status["login_successful"] = login.accepted
        return login.accepted

    async def close():
        login.closed = True

    login.test_loggedin, login.close = test_loggedin, close

    class Proxy:
        def __init__(self, _login, base_url):
            self.base = base_url

        def access_url(self):
            return self.base

        async def all_handler(self, request):
            login.authorization_code = "code"
            return aiohttp.web.Response(text="done")

    async def remember(_login, email, domain, _alexapy):
        return (email, domain)

    monkeypatch.setattr(proxies, "AlexaProxy", Proxy)
    monkeypatch.setattr(amp, "load_alexapy", lambda: object())
    monkeypatch.setattr(amp, "session_dir", lambda: tmp_path / "alexa")
    monkeypatch.setattr(amp, "_create_login", lambda *a, **k: login)
    monkeypatch.setattr(home, "_remember", remember)
    return login


def _free_port() -> int:
    import socket  # noqa: PLC0415

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _sign_in(visit: bool, **options):
    import aiohttp  # noqa: PLC0415

    links: list[str] = []
    task = asyncio.create_task(home.sign_in("a@example.com", "amazon.fr", note=links.append,
                                            port=_free_port(), **options))
    while not links and not task.done():
        await asyncio.sleep(0.01)
    if visit and links:
        async with aiohttp.ClientSession() as browser, browser.get(links[0]) as answer:
            assert await answer.text() == "done"
    return await task


def test_a_sign_in_ends_when_amazon_gives_its_code(page):
    assert asyncio.run(_sign_in(True)) == ("a@example.com", "amazon.fr")
    assert page.closed


def test_a_sign_in_amazon_refuses_is_an_error(page):
    page.accepted = False
    with pytest.raises(amp.AmpLoginFailed, match="did not accept"):
        asyncio.run(_sign_in(True))
    assert page.closed


def test_a_sign_in_nobody_makes_ends_by_itself(page):
    with pytest.raises(amp.AmpLoginFailed, match="nobody signed in"):
        asyncio.run(_sign_in(False, minutes=0))
