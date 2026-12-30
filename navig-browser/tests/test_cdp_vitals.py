"""`navig cdp vitals` — the pure parts: medians, byte buckets, input validation."""
from __future__ import annotations


from navig_browser import vitals


def test_summarise_takes_the_median_of_each_metric():
    runs = [
        {"fcp": 100, "lcp": 300, "load": 900, "tbt": 50, "cls": 0.01, "scriptKB": 10, "errors": 0},
        {"fcp": 120, "lcp": 280, "load": 1100, "tbt": 70, "cls": 0.03, "scriptKB": 12, "errors": 0},
        {"fcp": 500, "lcp": 900, "load": 3000, "tbt": 900, "cls": 0.02, "scriptKB": 11, "errors": 1},
    ]
    out = vitals.summarise(runs)
    assert out["fcp"] == 120 and out["lcp"] == 300 and out["load"] == 1100
    assert out["tbt"] == 70 and out["scriptKB"] == 11 and out["cls"] == 0.02
    # One crash in any run is news — never smoothed away by a median.
    assert out["errors"] == 1
    assert out["runs"] == 3


def test_summarise_skips_a_metric_the_page_never_produced():
    # A page that paints only a canvas has no contentful paint: no number, not a zero.
    out = vitals.summarise([{"fcp": None, "load": 10, "errors": 0}, {"fcp": None, "load": 20, "errors": 0}])
    assert "fcp" not in out and out["load"] == 15


def test_summarise_of_nothing_is_empty():
    assert vitals.summarise([]) == {}


def test_bytes_land_in_the_bucket_of_their_resource_type():
    assert vitals.bucket("Script") == "scriptKB"
    assert vitals.bucket("Stylesheet") == "cssKB"
    assert vitals.bucket("Image") == "otherKB"
    assert vitals.bucket(None) == "otherKB"


def test_bad_inputs_fail_before_any_browser_is_launched(monkeypatch):
    from navig_browser import cdp_actions

    def boom(*_a, **_k):  # a launch here would leak a browser for a typo
        raise AssertionError("launched a browser for invalid input")

    monkeypatch.setattr(cdp_actions, "new", boom)
    for kwargs, needle in [({"device": "watch"}, "unknown device"),
                           ({"network": "dialup"}, "unknown network"),
                           ({"runs": 0}, "at least 1")]:
        out = vitals.run_vitals(["https://example.com"], **kwargs)
        assert out["ok"] is False and needle in out["error"]


def test_a_launched_browser_is_stopped_even_when_measuring_fails(monkeypatch):
    from navig_browser import cdp_actions, cdp_runtime

    stopped: list[int] = []
    monkeypatch.setattr(cdp_actions, "new", lambda **_k: {"ok": True, "port": 9555})
    monkeypatch.setattr(cdp_actions, "stop", lambda port=None, **_k: stopped.append(port) or {"ok": True})

    def failing_run(coro, timeout=None):
        coro.close()
        raise TimeoutError()

    monkeypatch.setattr(cdp_runtime, "run", failing_run)
    try:
        vitals.run_vitals(["https://example.com"])
    except TimeoutError:
        pass
    assert stopped == [9555]


def test_an_existing_browser_is_never_stopped(monkeypatch):
    from navig_browser import cdp_actions, cdp_runtime

    stopped: list[int] = []
    monkeypatch.setattr(cdp_actions, "stop", lambda port=None, **_k: stopped.append(port) or {"ok": True})

    def fake_run(coro, timeout=None):
        coro.close()
        return {"ok": True, "results": {}}

    monkeypatch.setattr(cdp_runtime, "run", fake_run)
    vitals.run_vitals(["https://example.com"], port=9222)
    assert stopped == []


def test_stop_is_never_called_from_inside_the_measuring_coroutine():
    # cdp_actions.stop blocks on the CDP loop; called from a coroutine ON that loop it
    # waits on itself (the run timed out and leaked its browser). Launch and stop
    # belong to run_vitals, the sync layer.
    import inspect

    src = inspect.getsource(vitals.measure_urls)
    assert "cdp_actions.stop(" not in src and "cdp_actions.new(" not in src


def test_the_wait_always_outlasts_the_work():
    # Shorter than the work and the runtime abandons the coroutine before its finally
    # stops the launched browser — a 120 s default leaked one on a 2-URL run.
    one = vitals.budget_seconds(1, 5, 4.0, 120_000)
    assert one >= 6 * (120 + 4) + vitals.LAUNCH_ALLOWANCE_S
    assert vitals.budget_seconds(2, 5, 4.0, 120_000) > one
    assert vitals.budget_seconds(1, 5, 4.0, 120_000) > 120
