"""Did this window convert differently from the baseline? One rule, one verdict.

Wilson 95 % interval for both sides, the relative change, the smallest lift this sample could
have detected, and a verdict that separates a statistically significant decline from a large
drop the sample cannot prove (still worth reverting: keeping a loss costs more than re-applying
a cheap change). The baseline changes only with ``--set-baseline``.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

Z = 1.959963984540054
#: Window lengths shown by ``--power``.
POWER_DAYS = (7, 14, 28, 56, 90)


def wilson(p: float, n: int) -> tuple[float, float]:
    if n <= 0:
        return 0.0, 0.0
    denom = 1 + Z * Z / n
    centre = (p + Z * Z / (2 * n)) / denom
    half = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def min_detectable_lift(p0: float, n0: int, n1: int) -> float | None:
    """Smallest relative lift over *p0* that a window of *n1* installs can show at 95 %."""
    if p0 <= 0 or n0 <= 0 or n1 <= 0:
        return None
    low, high = 1.0, min(1.0 / p0, 100.0)
    for _ in range(100):
        mid = (low + high) / 2
        p1 = min(p0 * mid, 0.999999)
        se = math.sqrt(p0 * (1 - p0) / n0 + p1 * (1 - p1) / n1)
        if se and (p1 - p0) / se >= Z:
            high = mid
        else:
            low = mid
    p1 = min(p0 * high, 0.999999)
    se = math.sqrt(p0 * (1 - p0) / n0 + p1 * (1 - p1) / n1)
    return high - 1.0 if se and (p1 - p0) / se >= Z - 1e-6 else None


def decide(p0: float, n0: int, p1: float, n1: int) -> str:
    if n0 <= 0 or n1 <= 0:
        return "undecidable (no installs)"
    se = math.sqrt(p0 * (1 - p0) / n0 + p1 * (1 - p1) / n1)
    if not se:
        return "undecidable"
    z = (p1 - p0) / se
    if z <= -Z:
        return "significant decline (revert)"
    if p0 and p1 < p0 * 0.70:
        return "large decline, not significant (revert by risk rule)"
    if z >= Z:
        return "significant improvement (keep)"
    if p1 > p0 * 1.05:
        return "directionally positive (keep; not significant at this n)"
    return "consistent with no change (keep)"


def compare(baseline: dict[str, Any], installs: int, paid: int) -> dict[str, Any]:
    n0, k0 = int(baseline["installs"]), int(baseline["paid"])
    p0 = k0 / n0 if n0 else 0.0
    p1 = paid / installs if installs else 0.0
    lift = min_detectable_lift(p0, n0, installs)
    return {
        "installs": installs,
        "paid": paid,
        "conversion_pct": round(p1 * 100, 2),
        "interval_pct": [round(v * 100, 2) for v in wilson(p1, installs)],
        "baseline": {**baseline, "conversion_pct": round(p0 * 100, 2),
                     "interval_pct": [round(v * 100, 2) for v in wilson(p0, n0)]},
        "relative_delta_pct": round((p1 / p0 - 1) * 100, 1) if p0 and installs else None,
        "min_detectable_lift_pct": None if lift is None else round(lift * 100, 1),
        "verdict": decide(p0, n0, p1, installs),
    }


def power_table(baseline: dict[str, Any]) -> list[dict[str, Any]]:
    """Per window length, at the baseline's daily install rate: what could be detected."""
    n0, k0 = int(baseline["installs"]), int(baseline["paid"])
    days0 = int(baseline.get("days") or 0)
    if not (n0 and days0):
        return []
    out = []
    for days in POWER_DAYS:
        n1 = round(n0 / days0 * days)
        lift = min_detectable_lift(k0 / n0, n0, n1)
        out.append({"days": days, "installs": n1,
                    "min_detectable_lift_pct": None if lift is None else round(lift * 100, 1)})
    return out


# ── baseline store ───────────────────────────────────────────────────────────


def baseline_path(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    from navig_sdk.host import data_dir

    return data_dir() / "store" / "window-baselines.json"


class BaselineError(RuntimeError):
    pass


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BaselineError(f"cannot read the baselines at {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise BaselineError(f"not a baseline file: {path}")
    # A single bare record is the whole-portfolio baseline.
    return {"all": data} if "installs" in data else data


def load_baseline(path: Path, key: str) -> dict[str, Any] | None:
    record = _read(path).get(key)
    if record is None:
        return None
    if not isinstance(record, dict) or "installs" not in record or "paid" not in record:
        raise BaselineError(f"the baseline for {key} in {path} has no installs/paid")
    return record


def save_baseline(path: Path, key: str, record: dict[str, Any]) -> None:
    """Replace one record, keeping the others. An unreadable file is never overwritten."""
    data = _read(path)
    data[key] = record
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def counts(data: dict[str, Any], *, days: int, app_id: str | None) -> tuple[int, int, str, str]:
    """``(installs, paid, first month, last month)`` from funnel data."""
    from navig_msstore.funnel import build_funnel

    report = build_funnel(data["products"], data["rows"], days=days)
    window = report["window"]
    if app_id is None:
        return report["totals"]["installs"], report["totals"]["paid_units"], window["from"], window["to"]
    for app in report["apps"]:
        if app.get("external_id") == app_id:
            return app["installs"], app["paid"], window["from"], window["to"]
    raise BaselineError(f"app {app_id} is not among the account's apps in this data")


def window_cmd(
    *,
    days: int,
    app_id: str | None,
    installs: int | None,
    paid: int | None,
    label: str,
    set_baseline: bool,
    baseline_file: Path | None,
    ledger: Path | None,
    live: bool,
    power: bool,
    as_json: bool,
) -> None:
    import typer

    from navig_msstore.funnel import LedgerUnavailable, load_ledger, load_live

    def fail(message: str, code: int = 1) -> None:
        typer.secho(message, fg=typer.colors.RED, err=True)
        raise typer.Exit(code)

    if (installs is None) != (paid is None):
        fail("--installs and --paid go together", 2)
    if installs is not None and not (0 <= paid <= installs):
        fail("--paid must be between 0 and --installs", 2)
    key = app_id or "all"
    path = baseline_path(baseline_file)
    source, span, newest = "supplied", None, ""
    try:
        if installs is None:
            if live:
                typer.echo(f"Reading Partner Center ({days} days)…", err=True)
                data, source = load_live(days=days), "live Partner Center"
            else:
                data, source = load_ledger(ledger), "ledger"
            installs, paid, first, last = counts(data, days=days, app_id=app_id)
            if not installs:
                newest = max((r["period"] for r in data["rows"] if r["units"]), default="")
            # The ledger holds whole months: say which, instead of pretending to N days.
            if source == "ledger":
                span = f"{first} to {last}, whole months"
        if set_baseline:
            record = {"installs": installs, "paid": paid, "days": days, "source": source}
            if span:
                record["months"] = span
            save_baseline(path, key, record)
            typer.echo(f"Baseline for {key}: {paid:,} paid / {installs:,} installs ({source}) saved to {path}")
            return
        baseline = load_baseline(path, key)
    except (LedgerUnavailable, BaselineError) as exc:
        fail(str(exc))
    if baseline is None:
        fail(f"no baseline for {key} yet — record one with --set-baseline")

    result = compare(baseline, installs, paid)
    result.update(app=key, label=label, source=source, months=span)
    if newest:
        result["newest_data"] = newest
    if power:
        result["power"] = power_table(baseline)
    if as_json:
        typer.echo(json.dumps(result))
        return
    base = result["baseline"]
    lift = result["min_detectable_lift_pct"]
    delta = result["relative_delta_pct"]
    typer.echo(
        f"window{f' [{label}]' if label else ''}: {paid:,} paid / {installs:,} installs "
        f"({source}{f', {span}' if span else ''}) = {result['conversion_pct']:.2f} % "
        f"(95 % CI {result['interval_pct'][0]:.2f}–{result['interval_pct'][1]:.2f} %)"
    )
    typer.echo(
        f"baseline: {base['paid']:,} paid / {base['installs']:,} installs = {base['conversion_pct']:.2f} % "
        f"(95 % CI {base['interval_pct'][0]:.2f}–{base['interval_pct'][1]:.2f} %)"
    )
    typer.echo(
        f"relative delta: {'—' if delta is None else f'{delta:+.1f} %'} · minimum detectable lift here: "
        f"{'none at this size' if lift is None else f'{lift:.1f} %'}"
    )
    typer.echo(f"verdict: {result['verdict']}")
    if newest:
        typer.echo(f"The {source} has nothing in this window; its newest data is {newest}. Add --live to read today's.")
    for row in result.get("power", []):
        value = row["min_detectable_lift_pct"]
        typer.echo(
            f"  {row['days']:>3} days ≈ {row['installs']:>7,} installs: "
            f"{'cannot detect any lift' if value is None else f'detects a lift of {value:.1f} % or more'}"
        )
