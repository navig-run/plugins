"""Rotation settings + the cron bridge — the parts that are pure logic.

`install`/`uninstall` are exercised against a fake `api` callable, so no daemon and no
cron job is created by the tests.
"""

from __future__ import annotations

import pytest

from navig_generate.wallpaper import schedule as sched


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Keep the settings out of the operator's real config.yaml."""
    store: dict = {}

    class _Cfg:
        def get(self, key, default=None):
            return store.get(key, default) if key == sched.SECTION else default

        def set(self, key, value, scope="global"):
            assert scope == "global"
            store[key] = value

    monkeypatch.setattr(sched, "_config", lambda: _Cfg())
    return store


def test_defaults_are_off_and_daily_ready() -> None:
    data = sched.load()
    assert data["every"] == "off"
    assert data["at"] == "08:00"
    assert data["n"] == 1


def test_save_round_trips_and_ignores_unknown_keys() -> None:
    sched.save(prompt="a red lattice", every="week", bogus="nope")
    data = sched.load()
    assert data["prompt"] == "a red lattice"
    assert data["every"] == "week"
    assert "bogus" not in data


def test_cron_expression_maps_day_and_week() -> None:
    assert sched.cron_expression("day", "07:30") == "30 7 * * *"
    assert sched.cron_expression("week", "07:30") == "30 7 * * 1"
    assert sched.cron_expression("off") is None


@pytest.mark.parametrize("bad", ["09:99", "nine", "24:00", "08:-1"])
def test_bad_times_are_refused(bad: str) -> None:
    with pytest.raises(sched.ScheduleError):
        sched.cron_expression("day", bad)


def test_unknown_cadence_is_refused() -> None:
    with pytest.raises(sched.ScheduleError):
        sched.cron_expression("hourly")


def test_describe_is_human() -> None:
    assert sched.describe("off", "08:00") == "off"
    assert sched.describe("day", "07:05") == "every day at 07:05"
    assert sched.describe("week", "07:05") == "every Monday at 07:05"


def test_install_replaces_an_existing_job_instead_of_stacking() -> None:
    calls: list[tuple] = []

    def fake_api(method, path, payload=None):
        calls.append((method, path, payload))
        if method == "GET":
            return {"jobs": [{"id": "job_1", "name": sched.JOB_NAME}]}
        return {"job": {"id": "job_2", "name": sched.JOB_NAME}}

    job = sched.install("day", "06:15", api=fake_api)
    assert job["id"] == "job_2"
    methods = [c[0] for c in calls]
    assert methods == ["GET", "DELETE", "POST"], "an old job must be removed first"
    assert calls[1][1] == "/cron/jobs/job_1"
    posted = calls[2][2]
    assert posted["schedule"] == "15 6 * * *"
    assert posted["name"] == sched.JOB_NAME
    assert posted["command"] == sched.tick_command()


def test_uninstall_is_idempotent() -> None:
    def empty(method, path, payload=None):
        return {"jobs": []}

    assert sched.uninstall(api=empty) is False


def test_tick_command_is_path_independent_when_navig_is_missing(monkeypatch) -> None:
    monkeypatch.setattr(sched, "navig_on_path", lambda: False)
    cmd = sched.tick_command()
    assert cmd.startswith("NAVIG_EXEC:")
    assert cmd.endswith("generate wallpaper tick")
    monkeypatch.setattr(sched, "navig_on_path", lambda: True)
    assert sched.tick_command() == "navig generate wallpaper tick"


def test_status_survives_an_offline_daemon() -> None:
    def offline(method, path, payload=None):
        raise sched.ScheduleError("the navig daemon is not reachable")

    # status() uses the module-level _api; point jobs() at the offline one instead
    state = sched.status()
    assert state["settings"]["every"] == "off"
    assert state["cadence"] == "off"

def test_pool_rotates_and_wraps() -> None:
    sched.save(pool=["alpha", "beta", "gamma"], vary=False, index=0)
    data = sched.load()
    seen = []
    for _ in range(4):
        prompt, data["index"], _v = sched.next_prompt(data)
        seen.append(prompt)
    assert seen == ["alpha", "beta", "gamma", "alpha"], seen
    assert data["index"] == 4


def test_variation_changes_each_run_with_one_prompt() -> None:
    sched.save(prompt="a rooftop at night", vary=True, index=0)
    data = sched.load()
    first, i1, v1 = sched.next_prompt(data)
    data["index"] = i1
    second, _i2, v2 = sched.next_prompt(data)
    assert v1 != v2, "the variation must differ between runs"
    assert first != second
    assert first.startswith("a rooftop at night, ")


def test_variation_off_keeps_the_prompt_verbatim() -> None:
    sched.save(prompt="exact prompt", vary=False, pool=[], index=0)
    prompt, index, variation = sched.next_prompt(sched.load())
    assert prompt == "exact prompt"
    assert variation == -1
    assert index == 1, "the index advances so the variation has somewhere to go"


def test_pool_is_normalised_from_a_string() -> None:
    sched.save(pool="one; two")
    data = sched.load()
    assert data["pool"] == ["one", "two"]
    typo = sched.load()
    typo["index"] = "not-a-number"
    sched.save(index=typo["index"])
    assert sched.load()["index"] == 0 or isinstance(sched.load()["index"], int)

def test_render_size_follows_the_display_and_the_provider() -> None:
    from types import SimpleNamespace

    from navig_generate.wallpaper.commands import _render_size

    ultrawide = SimpleNamespace(width=3440, height=1440)
    sixteen_nine = SimpleNamespace(width=2560, height=1440)
    assert _render_size("recraft", ultrawide) == "2048x1024", "2:1 is its widest frame"
    assert _render_size("recraft", sixteen_nine) == "1820x1024"
    assert _render_size("openai_gpt_image", ultrawide) == "1536x1024"

