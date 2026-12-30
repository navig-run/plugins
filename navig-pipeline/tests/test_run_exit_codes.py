"""`navig content run` reports a failed run with its exit code.

The stage ledger always printed failures, but the command returned 0 — so a script
(or a `navig apply` step) could not tell a run whose script stage 401'd from one that
produced a draft. Same for a `--live` publish that delivered to nobody: error text,
exit 0. The plugin contract is non-zero when it prints an error.
"""

from __future__ import annotations

import json

from typer.testing import CliRunner

from navig_pipeline.commands.pipeline import pipeline_app
from navig_pipeline.pipeline import PipelineReport

runner = CliRunner()


def _report(*, failed: bool, artifact: str | None = "/tmp/draft.md") -> PipelineReport:
    rep = PipelineReport()
    rep.add("acquire", "skipped", "no source")
    rep.add("script", "failed" if failed else "ran", "boom" if failed else "ok",
            artifact=None if failed else artifact)
    return rep


def _fake_run(rep: PipelineReport):
    async def _run(**_kwargs):
        return rep

    return _run


def _receipt(ok: bool):
    return Simple(ok=ok)


class Simple:
    def __init__(self, **kw) -> None:
        self.__dict__.update(kw)

    def to_dict(self):  # the report JSON-serialises receipts through this
        return dict(self.__dict__)


def _invoke(monkeypatch, rep: PipelineReport, argv: list[str]):
    monkeypatch.setattr("navig_pipeline.pipeline.run_pipeline", _fake_run(rep))
    return runner.invoke(pipeline_app, argv)


def test_all_stages_ok_exits_zero_with_json(monkeypatch):
    res = _invoke(monkeypatch, _report(failed=False), ["run", "--topic", "t", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["stages"][1]["status"] == "ran"


def test_a_failed_stage_exits_one_but_still_prints_the_json_report(monkeypatch):
    res = _invoke(monkeypatch, _report(failed=True), ["run", "--topic", "t", "--json"])
    assert res.exit_code == 1, res.output
    payload = json.loads(res.stdout)  # machine-readable output is untouched
    assert payload["stages"][1]["status"] == "failed"


def test_a_failed_stage_exits_one_on_the_human_path_too(monkeypatch):
    res = _invoke(monkeypatch, _report(failed=True), ["run", "--topic", "t"])
    assert res.exit_code == 1, res.output


def test_dry_run_with_everything_ok_exits_zero(monkeypatch):
    res = _invoke(monkeypatch, _report(failed=False), ["run", "--topic", "t"])
    assert res.exit_code == 0, res.output


def test_live_publish_delivering_to_nobody_exits_one(monkeypatch):
    rep = _report(failed=False)
    rep.receipts = [_receipt(ok=False)]
    res = _invoke(monkeypatch, rep, ["run", "--topic", "t", "--live"])
    assert res.exit_code == 1, res.output


def test_live_publish_delivering_everywhere_exits_zero(monkeypatch):
    rep = _report(failed=False)
    rep.receipts = [_receipt(ok=True), _receipt(ok=True)]
    res = _invoke(monkeypatch, rep, ["run", "--topic", "t", "--live", "--json"])
    assert res.exit_code == 0, res.output


def test_missing_inputs_still_exit_two(monkeypatch):
    res = runner.invoke(pipeline_app, ["run"])
    assert res.exit_code == 2
