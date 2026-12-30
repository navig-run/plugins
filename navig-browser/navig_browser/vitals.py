"""Cold-load web vitals for one or more URLs — ``navig cdp vitals``.

Each run opens a fresh page with the HTTP cache off, emulates a device, a CPU and a
network, loads the URL, lets it settle, and reads what the browser measured itself:
FCP and LCP (PerformanceObserver), CLS, long tasks and their blocking time (a TBT
proxy), the wall time to the load event, the JS heap, and the bytes and requests the
page downloaded by type. The reported figure is the MEDIAN of the runs; one warm-up
load per URL is discarded so the first run does not also pay for a cold server.

Why it exists: a before/after claim needs the same conditions on both sides. The
probe this replaces was rewritten by hand twice in one week because it lived in a
scratch folder; the numbers it produced decided what shipped.

The browser is NAVIG's own: an isolated headless session (``cdp new``) launched for
the measurement and stopped afterwards, unless ``port`` names one you already run.
"""
from __future__ import annotations

import asyncio
import time
from statistics import median
from typing import Any

# Network presets (CDP Network.emulateNetworkConditions). Throughput in bytes/s.
NETWORKS: dict[str, dict[str, Any] | None] = {
    "none": None,
    # A slow mobile link: the conditions Schema's A/B runs used (1.6 Mbps, 150 ms).
    "slow": {"latency": 150, "downloadThroughput": 1.6e6 / 8, "uploadThroughput": 750e3 / 8},
    "fast": {"latency": 40, "downloadThroughput": 10e6 / 8, "uploadThroughput": 5e6 / 8},
}

DEVICES: dict[str, dict[str, Any]] = {
    "mobile": {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
    "desktop": {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
}

# Installed before the page's own scripts: the browser's own measurements, buffered.
OBSERVER_SCRIPT = """
window.__navigVitals = { lcp: 0, fcp: 0, cls: 0, longTasks: 0, tbt: 0 };
(() => {
  const v = window.__navigVitals;
  const watch = (type, fn) => { try { new PerformanceObserver((l) => l.getEntries().forEach(fn)).observe({ type, buffered: true }); } catch (e) {} };
  watch('largest-contentful-paint', (e) => { v.lcp = e.startTime; });
  watch('paint', (e) => { if (e.name === 'first-contentful-paint') v.fcp = e.startTime; });
  watch('layout-shift', (e) => { if (!e.hadRecentInput) v.cls += e.value; });
  watch('longtask', (e) => { v.longTasks += 1; v.tbt += Math.max(0, e.duration - 50); });
})();
"""

METRICS = ("scriptKB", "cssKB", "otherKB", "requests", "fcp", "lcp", "load", "tbt",
           "longTasks", "cls", "heapMB")


LAUNCH_ALLOWANCE_S = 120.0
PER_LOAD_MARGIN_S = 10.0


def budget_seconds(n_urls: int, runs: int, settle: float, timeout_ms: int) -> float:
    """The longest a whole measurement can take: launch, then for every URL one
    warm-up plus ``runs`` loads, each bounded by the load timeout + settle + a margin.

    The caller waits exactly this long. It must never be SHORTER than the work: the
    shared CDP runtime abandons a coroutine that outlives its wait, the ``finally``
    that stops the launched browser never runs, and the browser leaks (it did, once,
    on a 120 s default wait).
    """
    per_load = timeout_ms / 1000 + settle + PER_LOAD_MARGIN_S
    return LAUNCH_ALLOWANCE_S + n_urls * (runs + 1) * per_load


def summarise(runs: list[dict]) -> dict:
    """Median of every metric across runs; ``errors`` is the max (one crash is news)."""
    if not runs:
        return {}
    out: dict[str, Any] = {}
    for key in METRICS:
        values = [r[key] for r in runs if r.get(key) is not None]
        if values:
            m = median(values)
            out[key] = round(m, 3) if key == "cls" else round(m, 1)
    out["errors"] = max(r.get("errors", 0) for r in runs)
    out["runs"] = len(runs)
    return out


def bucket(resource_type: str | None) -> str:
    """Which byte counter a CDP resource type adds to."""
    if resource_type == "Script":
        return "scriptKB"
    if resource_type == "Stylesheet":
        return "cssKB"
    return "otherKB"


async def _measure(context, url: str, *, device: dict, cpu: float, network: dict | None,
                   block: list[str], settle: float, timeout_ms: int) -> dict:
    page = await context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)[:200]))
    try:
        s = await context.new_cdp_session(page)
        await s.send("Network.enable")
        await s.send("Network.setCacheDisabled", {"cacheDisabled": True})
        await s.send("Network.clearBrowserCache")
        if block:
            await s.send("Network.setBlockedURLs", {"urls": block})
        await s.send("Emulation.setDeviceMetricsOverride", device)
        if cpu and cpu > 1:
            await s.send("Emulation.setCPUThrottlingRate", {"rate": cpu})
        if network:
            await s.send("Network.emulateNetworkConditions", {"offline": False, **network})
        await s.send("Performance.enable")

        kinds: dict[str, str | None] = {}
        totals = {"scriptKB": 0.0, "cssKB": 0.0, "otherKB": 0.0, "requests": 0}

        def on_response(p: dict) -> None:
            kinds[p["requestId"]] = p.get("type")

        def on_finished(p: dict) -> None:
            totals[bucket(kinds.get(p["requestId"]))] += p.get("encodedDataLength", 0) / 1024
            totals["requests"] += 1

        s.on("Network.responseReceived", on_response)
        s.on("Network.loadingFinished", on_finished)

        await page.add_init_script(OBSERVER_SCRIPT)
        start = time.monotonic()
        await page.goto(url, wait_until="load", timeout=timeout_ms)
        load_ms = (time.monotonic() - start) * 1000
        await asyncio.sleep(settle)
        v = await page.evaluate("window.__navigVitals || {}")
        metrics = (await s.send("Performance.getMetrics")).get("metrics", [])
        heap = next((m["value"] for m in metrics if m["name"] == "JSHeapUsedSize"), 0)
        return {
            **{k: round(totals[k], 1) for k in ("scriptKB", "cssKB", "otherKB")},
            "requests": totals["requests"],
            "fcp": v.get("fcp") or None, "lcp": v.get("lcp") or None,
            "load": round(load_ms), "tbt": round(v.get("tbt", 0)),
            "longTasks": v.get("longTasks", 0), "cls": v.get("cls", 0),
            "heapMB": round(heap / 1048576, 1), "errors": len(errors),
        }
    finally:
        await page.close()


def _validate(device: str, network: str, runs: int) -> str | None:
    if device not in DEVICES:
        return f"unknown device {device!r}; one of {', '.join(DEVICES)}"
    if network not in NETWORKS:
        return f"unknown network {network!r}; one of {', '.join(NETWORKS)}"
    if runs < 1:
        return "runs must be at least 1"
    return None


async def measure_urls(urls: list[str], *, port: int, runs: int = 5, device: str = "mobile",
                       cpu: float = 4.0, network: str = "slow", block: list[str] | None = None,
                       settle: float = 4.0, timeout_ms: int = 120_000) -> dict:
    """Median cold-load vitals per URL, measured in the debug browser on ``port``.
    Runs ON the CDP loop — it must never call a sync cdp_actions helper (those block
    on this same loop and deadlock)."""
    from navig_browser import cdp_actions

    if (err := _validate(device, network, runs)) is not None:
        return {"ok": False, "error": err}
    bridge = await cdp_actions._bridge(port)
    context = bridge._context
    results: dict[str, Any] = {}
    failures: dict[str, str] = {}
    for url in urls:
        opts = dict(device=DEVICES[device], cpu=cpu, network=NETWORKS[network],
                    block=list(block or []), settle=settle, timeout_ms=timeout_ms)
        try:
            await _measure(context, url, **opts)  # warm-up, discarded
            samples = [await _measure(context, url, **opts) for _ in range(runs)]
            results[url] = summarise(samples)
        except Exception as exc:  # noqa: BLE001 — one bad URL must not lose the others
            failures[url] = str(exc).splitlines()[0][:300]
    return {
        "ok": not failures,
        "conditions": {"device": device, "cpu": cpu, "network": network,
                       "block": list(block or []), "runs": runs, "settle": settle,
                       "cache": "disabled", "statistic": "median"},
        "results": results,
        **({"failures": failures, "error": f"{len(failures)} URL(s) failed"} if failures else {}),
    }


def run_vitals(urls: list[str], *, port: int | None = None, runs: int = 5, device: str = "mobile",
               cpu: float = 4.0, network: str = "slow", block: list[str] | None = None,
               settle: float = 4.0, timeout_ms: int = 120_000) -> dict:
    """Synchronous entry point. Launches an isolated headless browser unless ``port``
    names a running one, measures on the CDP loop, and ALWAYS stops what it launched.

    Launch and stop happen here, off the CDP loop: ``cdp_actions.new``/``stop`` block on
    that loop, so calling them from inside the measuring coroutine deadlocked it (the
    run timed out and leaked the browser it had launched).
    """
    from navig_browser import cdp_actions
    from navig_browser.cdp_runtime import run as rt_run

    if (err := _validate(device, network, runs)) is not None:
        return {"ok": False, "error": err}
    owned = port is None
    if owned:
        launched = cdp_actions.new(headless=True, context="script")
        if not launched.get("ok"):
            return {"ok": False, "error": f"could not start a browser: {launched.get('error')}"}
        port = launched["port"]
    try:
        return rt_run(
            measure_urls(urls, port=port, runs=runs, device=device, cpu=cpu, network=network,
                         block=block, settle=settle, timeout_ms=timeout_ms),
            timeout=budget_seconds(len(urls), runs, settle, timeout_ms),
        )
    finally:
        if owned:
            cdp_actions.stop(port)
