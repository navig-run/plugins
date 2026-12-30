"""The CLI contract — exit codes, --json, and the two-command happy path."""

from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.unit

typer_testing = pytest.importorskip("typer.testing", reason="typer not installed")


def _runner():
    from typer.testing import CliRunner

    from navig_deliverables.commands.deliverable import app

    return CliRunner(), app


class TestDoctor:
    def test_reports_every_format_and_the_fix(self):
        runner, app = _runner()
        result = runner.invoke(app, ["doctor", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        formats = {row["format"]: row for row in payload["emitters"]}
        assert set(formats) == {"docx", "pptx", "xlsx"}
        # xlsx is built (M2): ready when the engine is installed, and then it must say
        # ready — never the old "M2 — planned, not built" note.
        ok, fix = formats["xlsx"]["ok"], formats["xlsx"]["fix"]
        assert fix == ("ready" if ok else "pip install 'navig-deliverables[xlsx]'"), fix
        assert "M2" not in fix
        # a missing emitter must still say what to do, not just that it is missing
        assert "navig-deliverables" in formats["pptx"]["fix"] or formats["pptx"]["ok"] is True
        assert "navig" in payload["templates"]

    def test_human_output_is_a_table(self):
        runner, app = _runner()
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 0
        assert "docx" in result.output


class TestTemplates:
    def test_lists_the_builtin(self):
        runner, app = _runner()
        result = runner.invoke(app, ["templates"])
        assert result.exit_code == 0
        assert "navig" in result.output

    def test_unknown_template_exits_1(self):
        runner, app = _runner()
        result = runner.invoke(app, ["templates", "nope"])
        assert result.exit_code == 1
        assert "unknown template" in result.output

    def test_shows_tokens(self):
        runner, app = _runner()
        result = runner.invoke(app, ["templates", "navig", "--json"])
        assert result.exit_code == 0
        assert json.loads(result.output)["colors"]["accent"] == "2CB9B0"


class TestSpecAndBuild:
    def test_spec_writes_a_starter_that_builds(self, tmp_path):
        pytest.importorskip("docx")
        runner, app = _runner()
        spec_path = tmp_path / "spec.json"

        written = runner.invoke(app, ["spec", "-o", str(spec_path)])
        assert written.exit_code == 0, written.output
        assert spec_path.is_file()

        validated = runner.invoke(app, ["validate", str(spec_path), "--json"])
        assert validated.exit_code == 0, validated.output
        assert json.loads(validated.output)["ok"] is True

        out = tmp_path / "report.docx"
        built = runner.invoke(app, ["build", str(spec_path), "-o", str(out)])
        assert built.exit_code == 0, built.output
        assert out.is_file() and out.stat().st_size > 4000

    def test_build_json_reports_the_result(self, tmp_path):
        pytest.importorskip("docx")
        runner, app = _runner()
        spec_path = tmp_path / "spec.json"
        runner.invoke(app, ["spec", "-o", str(spec_path)])
        out = tmp_path / "report.docx"

        result = runner.invoke(app, ["build", str(spec_path), "-o", str(out), "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["kind"] == "docx"
        assert payload["bytes"] > 0
        assert payload["unverified"] == 0

    def test_a_broken_spec_exits_1_with_reasons(self, tmp_path):
        runner, app = _runner()
        spec_path = tmp_path / "broken.json"
        spec_path.write_text(
            json.dumps({"meta": {"title": "x"}, "blocks": [{"type": "table", "columns": ["a"],
                                                            "rows": [[1, 2, 3]]}]}),
            encoding="utf-8",
        )
        result = runner.invoke(app, ["validate", str(spec_path)])
        assert result.exit_code == 1
        assert "row 1 has 3 cells" in result.output

    def test_an_unreadable_spec_exits_1(self, tmp_path):
        runner, app = _runner()
        result = runner.invoke(app, ["validate", str(tmp_path / "missing.json")])
        assert result.exit_code == 1
        assert "spec not found" in result.output

    def test_unsupported_output_format_exits_1(self, tmp_path):
        runner, app = _runner()
        spec_path = tmp_path / "spec.json"
        runner.invoke(app, ["spec", "-o", str(spec_path)])
        result = runner.invoke(app, ["build", str(spec_path), "-o", str(tmp_path / "r.pdf")])
        assert result.exit_code == 1
        assert "must be one of" in result.output


class TestInspect:
    def test_reads_back_a_built_docx(self, tmp_path):
        pytest.importorskip("docx")
        runner, app = _runner()
        spec_path = tmp_path / "spec.json"
        runner.invoke(app, ["spec", "-o", str(spec_path)])
        out = tmp_path / "report.docx"
        runner.invoke(app, ["build", str(spec_path), "-o", str(out)])

        result = runner.invoke(app, ["inspect", str(out), "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["kind"] == "docx"
        assert payload["tables"] == 1
        assert payload["title"] == "Untitled deliverable"

    def test_missing_file_exits_1(self, tmp_path):
        runner, app = _runner()
        result = runner.invoke(app, ["inspect", str(tmp_path / "nope.docx")])
        assert result.exit_code == 1
