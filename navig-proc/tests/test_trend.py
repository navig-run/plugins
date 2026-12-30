"""`navig proc trend`: samples, the comparison between them, and the leak verdict."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import psutil
import pytest
from typer.testing import CliRunner

from navig_proc import trend
from navig_proc.commands.proc import proc_app

NOW = datetime.now(timezone.utc)


def sample(hours_ago: float, families=None, cpu=None, **system) -> dict:
    return {
        "ts": (NOW - timedelta(hours=hours_ago)).isoformat(),
        "families": {
            n: {"count": 1, "ws_mb": mb, "handles": 5, "threads": 2, "started": started, "private_mb": mb}
            for n, (mb, started) in (families or {}).items()
        },
        "cpu_families": cpu or {},
        **system,
    }


def write(folder, samples) -> None:
    folder.mkdir(exist_ok=True)
    for s in samples:
        day = datetime.fromisoformat(s["ts"]).astimezone()
        with (folder / f"history-{day:%Y%m%d}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(s) + "\n")


def test_a_real_sample_names_this_process(tmp_path):
    taken, path = trend.record(tmp_path)
    assert json.loads(path.read_text(encoding="utf-8")) == taken
    assert taken["procs"] > 1 and 0 <= taken["cpu_pct"] <= 100
    python = taken["families"][psutil.Process().name().removesuffix(".exe")]
    assert python["private_mb"] > 1
    assert abs(python["started"] - NOW.timestamp()) < 366 * 86400


def test_old_day_files_are_dropped_and_other_files_kept(tmp_path):
    for name in ("history-20200101.jsonl", "notes.txt"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    trend.record(tmp_path, sample=sample(0))
    left = {p.name for p in tmp_path.iterdir()}
    assert "notes.txt" in left and "history-20200101.jsonl" not in left


def test_history_reads_the_window_and_skips_a_torn_line(tmp_path):
    write(tmp_path, [sample(30), sample(2), sample(1)])
    today = tmp_path / f"history-{datetime.now():%Y%m%d}.jsonl"
    with today.open("a", encoding="utf-8") as fh:
        fh.write('{"ts": "2026-')
    assert len(trend.read_history(24, tmp_path)) == 2


def test_times_written_by_the_old_script_are_read():
    moment = trend._when({"ts": "2026-12-28T16:21:34.2898562+01:00"})
    assert moment == datetime(2026, 12, 28, 15, 21, 34, 289856, tzinfo=timezone.utc)


def test_cpu_survives_a_restart_and_ignores_a_newcomers_lifetime():
    rows = trend._cpu([
        sample(3, cpu={"app": 1000}), sample(2, cpu={"app": 1100}),
        sample(1, cpu={"app": 5, "old": 99999}), sample(0, cpu={"app": 25, "old": 99999}),
    ])
    assert [(r["name"], r["seconds"]) for r in rows] == [("app", 120)]


@pytest.mark.parametrize(("rate", "verdict"), [(150, "leak"), (60, "likely-leak"), (20, "growing"), (1, "flat")])
def test_leak_verdict(rate, verdict):
    found = trend.program_report([sample(4, {"App": (100, 1)}), sample(0, {"App": (100 + 4 * rate, 1)})], "app.exe")
    assert (found["verdict"], found["mb_per_hour"]) == (verdict, rate)


def test_growth_is_measured_since_the_last_start():
    found = trend.program_report([
        sample(6, {"App": (4000, 100)}), sample(3, {"App": (200, 900)}), sample(0, {"App": (230, 900)}),
    ], "App")
    assert (found["restarts"], found["growth_mb"], found["verdict"]) == (1, 30, "growing")


def test_too_little_time_gives_no_verdict_and_unknown_is_none():
    samples = [sample(0.2, {"App": (100, 1)}), sample(0, {"App": (900, 1)})]
    assert trend.program_report(samples, "App")["verdict"] == "too-early"
    assert trend.program_report(samples, "Other") is None


def test_the_kernel_pool_is_blamed_only_when_the_cache_did_not_grow():
    def pool(**cache):
        ends = [{k: v[i] for k, v in cache.items()} for i in (0, 1)]
        return trend.report([sample(2, pool_paged_gb=2.0, **ends[0]), sample(0, pool_paged_gb=4.0, **ends[1])])["findings"]

    assert "driver is leaking" in pool(file_cache_gb=(5.0, 5.0))[0]
    assert pool(file_cache_gb=(5.0, 9.0)) == []
    assert pool() == []


def test_more_processes_explain_more_handles():
    def rise(procs):
        return trend.report([sample(2, handles=100_000, procs=500), sample(0, handles=150_000, procs=procs)])["findings"]

    assert "Handles rose by 50,000" in rise(500)[0]
    assert rise(750) == []


def test_command(tmp_path):
    run = CliRunner().invoke
    folder = tmp_path / "h"
    folder.mkdir()
    assert run(proc_app, ["trend", "--history", str(folder)]).exit_code == 1
    write(folder, [sample(2, {"App": (100, 1)}, commit_gb=10.0), sample(0, {"App": (1500, 1)}, commit_gb=12.0)])
    shown = run(proc_app, ["trend", "--history", str(folder)])
    assert shown.exit_code == 0 and "App grew 1,400 MB" in " ".join(shown.output.split())
    one = json.loads(run(proc_app, ["trend", "app", "--history", str(folder), "--json"]).output)
    assert one["verdict"] == "leak"
    assert run(proc_app, ["trend", "nothing", "--history", str(folder)]).exit_code == 1
