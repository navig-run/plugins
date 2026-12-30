"""The Home app's API, its chat tools, and the module they share."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from navig_home import accounts, deck_routes, finder, inventory, paths, scenes, service, speech
from navig_home.errors import NotFound, SceneError, UsageError
from navig_home.inventory import Device
from navig_home.providers.base import ProviderError

LAMP = Device("lamp", "Desk lamp", "office", "light", "govee", address="192.0.2.10",
              capabilities=["power", "brightness", "color"])
KITCHEN = Device("kitchen", "Kitchen lamp", "kitchen", "light", "tuya", address="192.0.2.11",
                 dev_id="abc", capabilities=["power"])
TV = Device("tv", "TV", "living room", "media", "tv", address="192.0.2.12",
            capabilities=["power", "volume", "media"])
ECHO = Device("echo", "Echo", "kitchen", "media", "alexa", dev_id="SERIAL",
              capabilities=["volume", "media"])
ROBOT = Device("robot", "Robot", "", "vacuum", "alexa", entity_id="e1",
               capabilities=["power", "vacuum"], actions={"start": "start the vacuum"})
WASHER = Device("washer", "Washer", "kitchen", "washer", "lg", dev_id="lg1",
                capabilities=["power", "sensor"])
EVERYTHING = [LAMP, KITCHEN, TV, ECHO, ROBOT, WASHER]


class House:
    """The providers' side: what was asked of each device, and which of them are dead."""

    def __init__(self):
        self.done: list[tuple] = []
        self.dead: set[str] = set()
        self.reads: list[str] = []
        self.shows: dict[str, list[dict]] = {}  # the next answers of a device that is slow

    def record(self, device, *what):
        if device.id in self.dead:
            raise ProviderError(f"{device.id} did not answer", "check its power")
        self.done.append((device.id, *what))
        return {}

    def state(self, device):
        self.reads.append(device.id)
        if device.id in self.dead:
            raise ProviderError(f"{device.id} did not answer", "check its power")
        if self.shows.get(device.id):
            return {"online": True, "attributes": {}, **self.shows[device.id].pop(0)}
        power = next((what[-1] for who, *what in reversed(self.done)
                      if who == device.id and what[0] == "power"), True)
        power = "on" if power else "off"
        return {"power": power, "state": power, "online": True, "attributes": {"battery": 80}}


@pytest.fixture
def house(monkeypatch):
    from navig_home import providers
    from navig_home.providers import lg

    inventory.save([Device(**vars(device)) for device in EVERYTHING])
    house = House()
    monkeypatch.setattr(service, "_listeners", [])
    service._seen.clear()
    service._told.clear()
    monkeypatch.setattr(service, "_LOCAL_PAUSE", 0.0)
    monkeypatch.setattr(service, "_CLOUD_PAUSE", 0.0)
    monkeypatch.setattr(providers, "state", house.state)
    monkeypatch.setattr(providers, "power", lambda d, on: house.record(d, "power", on))
    monkeypatch.setattr(providers, "apply", lambda d, command: house.record(d, "set", command))
    monkeypatch.setattr(providers, "vacuum_action", lambda d, act: house.record(d, "vacuum", act))
    monkeypatch.setattr(lg, "control", lambda d, act: house.record(d, "cycle", act))
    for device in EVERYTHING:
        monkeypatch.setattr(providers.provider_for(device), "ready",
                            lambda: providers.Readiness("x", True, "ok", ""))
    return house


def call(kind: str, path: str, given: dict | None = None, *, owner: bool = True):
    """One request to a route, as the gateway makes it."""

    class Request(dict):
        method, query = kind, given or {}

        async def json(self):
            if given is None:
                raise ValueError("no body")
            return given

    Request.path = f"/api/deck/home/{path}"
    work = (deck_routes.GET if kind == "GET" else deck_routes.POST)[path]
    reply = asyncio.run(deck_routes._route(work)(Request(deck_auth_local=owner)))
    return reply.status, json.loads(reply.body)


# ── reading ──────────────────────────────────────────────────────────────


def test_the_list_asks_no_device_and_keeps_addresses_to_itself(house):
    finder.save({"m": finder.Found("m", "192.0.2.56", label="Govee light", kind="light",
                                   provider="govee", state=finder.NEEDS_YOU, needs="LAN Control"),
                 "r": finder.Found("r", "192.0.2.10", state=finder.READY),
                 "x": finder.Found("x", "192.0.2.54", vendor="Someone")})
    status, body = call("GET", "devices")
    assert status == 200 and house.reads == []
    data = body["data"]
    assert [row["id"] for row in data["devices"]] == [d.id for d in EVERYTHING]
    assert "SERIAL" not in json.dumps(data["devices"]) and "192.0.2" not in json.dumps(
        data["devices"])
    assert [row["needs"] for row in data["waiting"]] == ["LAN Control"]
    assert [row["vendor"] for row in data["others"]] == ["Someone"]
    assert {row["id"] for row in data["devices"] if row["asks_first"]} == {"washer"}


def test_a_dead_device_says_so(house):
    house.dead.add("lamp")
    status, body = call("GET", "state", {"id": "lamp"})
    assert status == 200
    assert body["data"]["ok"] is False
    assert (body["data"]["error"], body["data"]["hint"]) == ("lamp did not answer",
                                                              "check its power")


def test_a_cloud_is_asked_once_a_minute_and_again_after_a_command(house, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(service.time, "monotonic", lambda: clock[0])
    for _ in range(3):
        call("GET", "state", {"id": "washer"})
        call("GET", "state", {"id": "lamp"})
        clock[0] += 10
    assert house.reads.count("washer") == 1 and house.reads.count("lamp") == 3
    call("POST", "action", {"id": "washer", "do": "pause"})
    assert house.reads.count("washer") == 2


ON, OFF = {"power": "on", "state": "on"}, {"power": "off", "state": "off"}


def test_after_a_command_the_answer_is_the_new_state_not_the_old_one(house):
    """A Govee light says "on" for some seconds after it was switched off."""
    house.shows["lamp"] = [ON, ON, OFF]
    status, body = call("POST", "action", {"id": "lamp", "do": "off"})
    assert (status, body["data"]["power"]) == (200, "off")
    assert house.reads == ["lamp"] * 3


def test_a_new_brightness_is_waited_for_too(house):
    house.shows["lamp"] = [{**ON, "attributes": {"brightness_pct": level}} for level in (100, 39)]
    _, body = call("POST", "action", {"id": "lamp", "do": "set", "values": {"brightness": 40}})
    assert body["data"]["attributes"] == {"brightness_pct": 39}


def test_a_scene_shows_the_new_states_too(house):
    call("POST", "scenes/save", {"label": "Dark", "steps": [{"device": "lamp", "power": "off"}]})
    call("POST", "scenes/run", {"name": "dark"})
    house.shows["lamp"] = [ON, OFF]
    assert call("GET", "state", {"id": "lamp"})[1]["data"]["power"] == "off"


def test_a_device_that_ignores_a_command_shows_what_it_really_does(house, monkeypatch):
    monkeypatch.setattr(service, "SETTLE_SECONDS", 0.0)
    house.shows["lamp"] = [ON]
    assert call("POST", "action", {"id": "lamp", "do": "off"})[1]["data"]["power"] == "on"
    assert service._told == {}


# ── acting ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("given", "expected"), [
    ({"id": "lamp", "do": "on"}, ("lamp", "power", True)),
    ({"id": "lamp", "do": "set", "values": {"brightness": 40}},
     ("lamp", "set", {"brightness": 40, "power": True})),
    ({"id": "tv", "do": "set", "values": {"volume": 0.3}}, ("tv", "set", {"volume": 0.3})),
    ({"id": "echo", "do": "pause"}, ("echo", "set", {"media": "pause"})),
    ({"id": "robot", "do": "dock"}, ("robot", "vacuum", "dock")),
    ({"id": "washer", "do": "stop"}, ("washer", "cycle", "stop")),
    ({"id": "washer", "do": "start", "asked": True}, ("washer", "cycle", "start")),
])
def test_an_action_reaches_the_device(house, given, expected):
    heard = []
    service.add_listener(heard.append)
    status, body = call("POST", "action", given)
    assert status == 200 and house.done == [expected]
    assert body["data"]["id"] == given["id"] and body["data"]["power"] == "on"
    assert heard == [{"kind": "device", "id": given["id"]}]


@pytest.mark.parametrize("given", [
    {"id": "washer", "do": "start"}, {"id": "washer", "do": "on"},
    {"id": "washer", "do": "start", "asked": "yes"},
    {"id": "lamp", "do": "explode"}, {"id": "lamp", "do": "set", "values": {"brightness": 400}},
    {"id": "lamp", "do": "set", "values": [1]}, {"id": "lamp", "do": "set"},
])
def test_an_action_that_must_not_happen_does_not(house, given):
    status, body = call("POST", "action", given)
    assert status == 400 and body["error"] and house.done == []


def test_unknown_device_dead_device_and_bad_body(house):
    house.dead.add("lamp")
    assert call("POST", "action", {"id": "nope", "do": "on"})[0] == 404
    assert call("POST", "action", {"id": "lamp", "do": "on"}) == (
        502, {"ok": False, "error": "lamp did not answer", "hint": "check its power"})
    assert call("POST", "action")[0] == 400


def test_someone_the_gateway_lets_in_is_not_the_owner(house):
    for path in deck_routes.GET:
        assert call("GET", path, {"id": "lamp"}, owner=False)[0] == 403
    for path in deck_routes.POST:
        assert call("POST", path, {"id": "lamp", "do": "on"}, owner=False)[0] == 403
    assert house.done == [] and len(inventory.load()) == len(EVERYTHING)


def test_naming_a_device_keeps_its_id(house):
    status, body = call("POST", "device", {"id": "lamp", "name": " Reading lamp ",
                                           "room": "bedroom"})
    assert status == 200 and body["data"]["name"] == "Reading lamp"
    device = inventory.find("lamp", inventory.load())
    assert (device.name, device.room, device.address) == ("Reading lamp", "bedroom", "192.0.2.10")
    assert call("POST", "device", {"id": "lamp", "name": " "})[0] == 502
    assert call("POST", "device/remove", {"id": "lamp"})[0] == 200
    assert "lamp" not in {d.id for d in inventory.load()}


# ── scenes ───────────────────────────────────────────────────────────────


def test_ready_made_scenes_fit_the_devices_of_this_home(house):
    by_name = {row["name"]: row for row in call("GET", "scenes")[1]["data"]["scenes"]}
    assert by_name["leaving"]["steps"] == [
        {"power": "off", "device": "lamp"}, {"power": "off", "device": "kitchen"},
        {"power": "off", "device": "tv"}, {"vacuum": "start", "device": "robot"}]
    assert by_name["movie"]["steps"] == [
        {"power": "on", "device": "tv"}, {"set": {"power": "on", "brightness": 20}, "device": "lamp"}]
    assert all(row["ready_made"] for row in by_name.values())
    assert scenes.ready_made([ECHO, WASHER]) == []


def test_leaving_starts_the_vacuum_although_a_lamp_is_dead(house):
    house.dead.add("lamp")
    status, body = call("POST", "scenes/run", {"name": "leaving"})
    assert status == 200 and body["data"]["failures"] == 1
    assert ("robot", "vacuum", "start") in house.done
    assert ("tv", "power", False) in house.done
    failed = [row for row in body["data"]["results"] if not row["ok"]]
    assert [(row["name"], row["error"]) for row in failed] == [("Desk lamp",
                                                                "lamp did not answer")]


def test_a_saved_scene_replaces_the_ready_made_one_until_it_is_removed(house):
    mine = [{"device": "tv", "power": "off"}, {"speak": "Bye"}]
    status, _ = call("POST", "scenes/save", {"name": "leaving", "label": "Leaving",
                                             "steps": mine})
    assert status == 200
    rows = {row["name"]: row for row in service.scene_list()}
    assert rows["leaving"]["steps"] == [{"power": "off", "device": "tv"}, {"speak": "Bye"}]
    assert rows["leaving"]["ready_made"] is False and "good-night" in rows
    assert call("POST", "scenes/remove", {"name": "leaving"})[0] == 200
    assert {row["name"]: row for row in service.scene_list()}["leaving"]["ready_made"]
    assert call("POST", "scenes/remove", {"name": "leaving"})[0] == 404


def test_saving_one_scene_keeps_what_the_file_holds_besides():
    target = paths.scenes_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("version: 1\nowner_note: keep\nscenes:\n- name: a\n  icon: star\n"
                      "  steps: [{delay: 1}]\n- name: b\n  steps: [{delay: 2}]\n",
                      encoding="utf-8")
    scenes.save_scene("Letter A", [{"speak": "hi"}], name="a")
    text = target.read_text(encoding="utf-8")
    assert "owner_note: keep" in text and "icon: star" in text
    assert [(s.name, s.label, len(s.steps)) for s in scenes.load()] == [("a", "Letter A", 1),
                                                                        ("b", "", 1)]


def test_a_broken_scenes_file_is_never_written_over():
    target = paths.scenes_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("scenes: [", encoding="utf-8")
    with pytest.raises(SceneError):
        scenes.save_scene("New", [{"speak": "hi"}])
    assert target.read_text(encoding="utf-8") == "scenes: ["


@pytest.mark.parametrize(("label", "steps"), [
    ("", [{"speak": "x"}]), ("Empty", []), ("Bad", [{"device": "tv"}]), ("Bad", ["x"]),
])
def test_a_scene_that_makes_no_sense_is_not_saved(label, steps):
    with pytest.raises(SceneError):
        scenes.save_scene(label, steps)
    assert not paths.scenes_path().exists()


def test_a_new_scene_never_replaces_another_one():
    assert scenes.save_scene("Вечер", [{"speak": "1"}]).name == "вечер"
    with pytest.raises(SceneError, match="already have"):
        scenes.save_scene("Вечер", [{"speak": "2"}])


def test_good_night_is_found_as_it_is_said(house):
    known = scenes.available(EVERYTHING)
    assert scenes.find(known, "good night").name == scenes.find(known, "Good-Night").name


def test_a_scene_asks_before_it_starts_the_washer(house):
    scenes.save_scene("Wash", [{"device": "washer", "power": "on"},
                               {"device": "tv", "power": "off"}])
    body = call("POST", "scenes/run", {"name": "wash"})[1]["data"]
    assert house.done == [("tv", "power", False)] and body["failures"] == 1
    call("POST", "scenes/run", {"name": "wash", "asked": True})
    assert ("washer", "power", True) in house.done


# ── looking, accounts ────────────────────────────────────────────────────


def _until(check, seconds=5.0):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "it never happened"
        time.sleep(0.01)


def test_two_looks_at_once_are_one(house, monkeypatch):
    import threading

    go, passes, heard = threading.Event(), [], []
    monkeypatch.setattr(finder, "run", lambda: passes.append(go.wait(5)))
    service.add_listener(heard.append)
    assert call("POST", "scan", {})[1]["data"] == {"started": True}
    assert call("GET", "devices")[1]["data"]["looking"] is True
    assert call("POST", "scan", {})[1]["data"] == {"started": False}
    go.set()
    _until(lambda: heard == [{"kind": "found"}])
    assert passes == [True] and call("GET", "devices")[1]["data"]["looking"] is False


def test_the_brands_never_show_a_secret(house, vault):
    vault["home/vesync/username"], vault["home/vesync/password"] = "me@example.com", "hunter2"
    body = json.dumps(call("GET", "connect")[1])
    assert "hunter2" not in body and "me@example.com" not in body
    brands = {row["brand"]: row for row in json.loads(body)["data"]["brands"]}
    assert set(brands) == set(accounts.BRANDS)
    assert [f["name"] for f in brands["vesync"]["fields"] if f["secret"]] == ["password"]


def test_connecting_answers_with_the_new_devices(house, monkeypatch):
    given = {}

    def connect(brand, values):
        given.update(brand=brand, values=values)
        return accounts.Added(brand, added=[LAMP], away=["Heater"])

    monkeypatch.setattr(accounts, "connect", connect)
    status, body = call("POST", "connect", {"brand": "vesync", "values": {"username": "a",
                                                                           "password": "b"}})
    assert status == 200 and given["values"] == {"username": "a", "password": "b"}
    assert [row["name"] for row in body["data"]["added"]] == ["Desk lamp"]
    assert body["data"]["away"] == ["Heater"]
    assert call("POST", "connect", {"brand": "govee"})[0] == 400
    assert call("POST", "connect", {"brand": "alexa"})[0] == 400


@pytest.mark.parametrize("accepted", [True, False])
def test_the_amazon_sign_in_gives_its_link_and_then_the_speakers(house, monkeypatch, accepted):
    from navig_home.providers import alexa

    class Page:
        signed = False

        async def sign_in(self, email, domain, *, note):
            assert (email, domain) == ("a@example.com", "amazon.fr")
            note("http://127.0.0.1:8791/")
            while not self.signed:
                await asyncio.sleep(0.01)
            if not accepted:
                raise RuntimeError("Amazon did not accept the session")

    page, connected = Page(), []
    monkeypatch.setattr(alexa, "_home", lambda: page)
    monkeypatch.setattr(accounts, "connect",
                        lambda brand, values: connected.append(brand) or accounts.Added(brand))
    values = {"brand": "alexa", "values": {"email": "a@example.com", "domain": "amazon.fr"}}
    first = call("POST", "connect", values)[1]["data"]["amazon"]
    assert (first["state"], first["link"]) == ("waiting", "http://127.0.0.1:8791/")
    assert call("POST", "connect", values)[1]["data"]["amazon"] == first  # still the same one
    page.signed = True
    _until(lambda: not service._amazon_busy.locked())
    after = call("GET", "connect")[1]["data"]["amazon"]
    assert after["link"] == ""
    assert after["state"] == ("done" if accepted else "failed")
    assert connected == (["alexa"] if accepted else [])


# ── chat tools ───────────────────────────────────────────────────────────


@pytest.fixture
def tool():
    pytest.importorskip("navig.tools.registry", reason="navig core not importable")
    from navig_home import agent_tools

    tools = {cls.name: cls() for cls in agent_tools.TOOLS}

    def run(tool_name, /, **args):
        return asyncio.run(tools[tool_name].run(args))

    return run


def test_lights_off_and_start_the_vacuum(house, tool):
    assert tool("home_control", kind="light", do="off").output["done"] == ["Desk lamp",
                                                                          "Kitchen lamp"]
    assert tool("home_control", kind="vacuum", do="start").success
    assert sorted(house.done) == [("kitchen", "power", False), ("lamp", "power", False),
                                  ("robot", "vacuum", "start")]


def test_chat_says_what_failed_and_does_not_call_it_done(house, tool):
    house.dead.add("lamp")
    result = tool("home_control", kind="light", do="off")
    assert result.success and result.output["done"] == ["Kitchen lamp"]
    assert result.output["failed"][0]["error"] == "lamp did not answer"
    result = tool("home_control", device="desk lamp", do="off")
    assert not result.success and "check its power" in result.error


def test_chat_settings(house, tool):
    assert tool("home_control", device="tv", volume=30).success
    assert tool("home_control", device="desk lamp", do="on", brightness=20).success
    assert house.done == [("tv", "set", {"volume": 0.3}), ("lamp", "power", True),
                          ("lamp", "set", {"brightness": 20, "power": True})]


@pytest.mark.parametrize("args", [
    {}, {"do": "off"}, {"device": "tv"}, {"device": "tv", "do": "fly"},
    {"kind": "light", "room": "attic", "do": "on"}, {"device": "washer", "do": "start"},
    {"kind": "washer", "do": "on"},
])
def test_chat_refuses_what_is_unclear_or_must_be_asked(house, tool, args):
    result = tool("home_control", **args)
    assert not result.success and result.error and house.done == []


def test_the_kitchen_off_leaves_the_washer_alone(house, tool):
    tool("home_control", room="Kitchen", do="off")
    assert "washer" not in {row[0] for row in house.done}


def test_only_the_appliance_tool_asks_first(house, tool):
    approval = pytest.importorskip("navig.tools.approval")
    registry = pytest.importorskip("navig.agent.agent_tool_registry")
    from navig_home import agent_tools

    approval.set_approval_policy(approval.ApprovalPolicy.CONFIRM_DESTRUCTIVE)
    mine = registry.AgentToolRegistry()
    for cls in agent_tools.TOOLS:
        mine.register(cls(), toolset="home")
    asks = {cls.name for cls in agent_tools.TOOLS if approval.needs_approval(cls.name)}
    assert asks == {"home_appliance"}
    assert all(cls.owner_only for cls in agent_tools.TOOLS)
    assert tool("home_appliance", device="washer", do="start").success
    assert house.done == [("washer", "cycle", "start")]
    assert not tool("home_appliance", device="tv", do="start").success


def test_chat_status_and_scene(house, tool):
    house.dead.add("tv")
    out = tool("home_status").output
    assert out["scenes"] == ["Leaving", "Good night", "Movie"]
    rows = {row["name"]: row for row in out["devices"]}
    assert rows["TV"]["not_answering"] == "tv did not answer" and "power" not in rows["TV"]
    assert rows["Desk lamp"]["details"] == {"battery": 80}
    result = tool("home_scene", name="leaving")
    assert result.success and [row["name"] for row in result.output["failed"]] == ["TV"]
    assert not tool("home_scene", name="party").success


def test_silence_is_not_reported_as_speech(house, tool, monkeypatch):
    monkeypatch.setattr(speech, "speak", lambda *a, **k: {
        "delivered": [], "skipped": [{"error": "Amazon said no", "hint": "sign in again"}]})
    result = tool("home_speak", text="dinner")
    assert not result.success and "Amazon said no" in result.error


def test_the_tools_wait_for_a_first_device(house):
    pytest.importorskip("navig.tools.registry")
    from navig_home import agent_tools

    assert agent_tools._has_devices()
    inventory.save([])
    assert not agent_tools._has_devices()


# ── wiring ───────────────────────────────────────────────────────────────


def test_the_module_offers_every_surface_it_has():
    pytest.importorskip("navig.modules.registry")
    from navig_home import plugin

    module = plugin._home_module_def()
    assert set(module.surfaces) == {"cli:home", "toolset:home", "os-tile:home"}
    assert module.app_category == "Life"


def test_the_gateway_serves_the_routes_and_tells_open_windows(house):
    pytest.importorskip("navig.modules.gate")
    from aiohttp import web

    from navig_home import plugin

    heard = []

    class Events:
        async def emit(self, kind, data):
            heard.append((kind, data))

    class Gateway:
        system_events = Events()

    class Event:
        context: dict = {}

    async def main():
        app = web.Application()
        app["gateway"] = Gateway()
        Event.context = {"app": app}
        plugin._register_deck_routes(Event)
        served = {(route.method, route.resource.canonical) for route in app.router.routes()}
        await asyncio.to_thread(service.changed, "device", id="lamp")
        await asyncio.sleep(0.05)
        return served

    served = asyncio.run(main())
    assert {("GET", f"/api/deck/home/{path}") for path in deck_routes.GET} <= served
    assert {("POST", f"/api/deck/home/{path}") for path in deck_routes.POST} <= served
    assert heard == [("home_update", {"kind": "device", "id": "lamp"})]


def test_pick_needs_something_to_go_on(house):
    with pytest.raises(UsageError):
        service.pick()
    with pytest.raises(NotFound, match="no device there"):
        service.pick(kind="climate")


def test_a_chat_in_navig_os_runs_the_same_tools(house):
    status, body = call("POST", "chat", {"tool": "home_control",
                                         "args": {"kind": "light", "do": "off"}})
    assert (status, body["data"]["done"]) == (200, ["Desk lamp", "Kitchen lamp"])
    assert call("POST", "chat", {"tool": "home_status"})[1]["data"]["devices"][0]["power"] == "off"


def test_a_chat_in_navig_os_cannot_start_the_washer_without_a_yes(house):
    wash = {"tool": "home_appliance", "args": {"device": "washer", "do": "start"}}
    assert call("POST", "chat", wash)[0] == 400
    assert call("POST", "chat", {"tool": "home_control",
                                 "args": {"device": "washer", "do": "on"}})[0] != 200
    assert house.done == []
    assert call("POST", "chat", {**wash, "asked": True})[0] == 200
    assert house.done == [("washer", "cycle", "start")]


@pytest.mark.parametrize("given", [{}, {"tool": "rm"}, {"tool": "home_status", "args": "all"}])
def test_the_chat_route_runs_nothing_else(house, given):
    assert call("POST", "chat", given)[0] == 400


def test_the_chat_route_is_for_the_owner_only(house):
    assert call("POST", "chat", {"tool": "home_status"}, owner=False)[0] == 403
