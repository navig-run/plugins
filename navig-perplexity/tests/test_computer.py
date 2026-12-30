"""The Computer surfaces: artifacts, skills, automations — and the credit gate."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig_perplexity import computer
from navig_perplexity.commands import perplexity as cli

from fake_driver import FakeDriver

runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    FakeDriver.instances = []
    FakeDriver.fail_at = None
    FakeDriver.answer_text = ""
    FakeDriver.sources = []
    FakeDriver.media_urls = []
    FakeDriver.sidebar_titles = []
    FakeDriver.surface_cards = {}
    FakeDriver.surface_text = {}
    FakeDriver.installed = []
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_SESSION_ID", "session-test")
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    monkeypatch.setattr(cli, "Driver", FakeDriver)
    return tmp_path


# ── parsing ────────────────────────────────────────────────────────────


def test_an_artifact_card_becomes_name_kind_and_meta():
    artifact = computer.artifact_from_text("Q3 launch report\nReport\n12 Oct 2026")
    assert artifact.name == "Q3 launch report"
    assert artifact.kind == "Report"
    assert "12 Oct 2026" in artifact.meta


def test_a_skill_card_keeps_author_and_description():
    skill = computer.skill_from_text(
        "Content creation\nby Perplexity\nPopular\nDraft marketing copy for blog and social.\nInstall"
    )
    assert skill.name == "Content creation"
    assert skill.author == "Perplexity"
    assert "marketing copy" in skill.summary
    assert skill.installed is False


def test_an_installation_is_detected_on_the_card():
    skill = computer.skill_from_text("Front-end designer\nby You\nInstalled")
    assert skill.installed is True


def test_an_automation_card_keeps_title_and_description():
    automation = computer.automation_from_text(
        "Hugging Face pricing monitor\nMonitor model pricing and tier updates."
    )
    assert automation.title.startswith("Hugging Face")
    assert "pricing" in automation.description


def test_the_credit_gate_is_recognised_from_the_app_text():
    assert computer.credits_needed("You need more credits to continue. Add credits")
    assert computer.credits_needed("Out of credits for Computer today")
    assert not computer.credits_needed("Automation created successfully")


def test_a_credit_refusal_explains_the_desktop_limit():
    reason = computer.parse_install_failure("You need more credits to continue")
    assert "credits" in reason
    assert "Computer tasks" in reason


# ── commands ───────────────────────────────────────────────────────────


def test_skills_lists_the_catalogue():
    FakeDriver.surface_cards = {
        "skills": [
            "Content creation\nby Perplexity\nDraft marketing copy.\nInstall",
            "Anatomy\nby wheresryan22\nBuild isometric SVG figures.\nInstall",
        ]
    }
    result = runner.invoke(cli.app, ["skills", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["count"] == 2
    assert payload["items"][0]["name"] == "Content creation"


def test_skills_search_filters_the_catalogue():
    FakeDriver.surface_cards = {
        "skills": ["Content creation\nDraft marketing copy.", "Anatomy\nIsometric SVG figures."]
    }
    payload = json.loads(runner.invoke(cli.app, ["skills", "--search", "svg", "--json"]).output)
    assert payload["count"] == 1
    assert payload["items"][0]["name"] == "Anatomy"


def test_skills_install_requires_confirmation():
    result = runner.invoke(cli.app, ["skills", "--install", "Content creation"])
    assert result.exit_code == 1
    assert "--yes" in result.output
    assert FakeDriver.installed == []


def test_skills_install_installs_the_named_skill():
    FakeDriver.surface_text = {"installed": "Content creation Installed"}
    result = runner.invoke(cli.app, ["skills", "--install", "Content creation", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["installed"] == "Content creation"
    assert FakeDriver.installed == ["Content creation"]


def test_an_install_refused_for_credits_is_reported_as_a_failure():
    FakeDriver.surface_text = {"installed": "You need more credits to continue Add credits"}
    result = runner.invoke(cli.app, ["skills", "--install", "Content creation", "--yes"])
    assert result.exit_code == 1
    assert "credits" in result.output


def test_automations_says_what_to_do_when_there_are_none():
    FakeDriver.surface_cards = {"automations": []}
    result = runner.invoke(cli.app, ["automations", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["count"] == 0


def test_automations_create_requires_confirmation():
    result = runner.invoke(cli.app, ["automations", "--create", "monitor X weekly"])
    assert result.exit_code == 1
    assert "--yes" in result.output


def test_automations_create_surfaces_the_credit_gate_instead_of_pretending():
    FakeDriver.surface_text = {"automations": "You need more credits to continue. Add credits"}
    result = runner.invoke(cli.app, ["automations", "--create", "monitor X weekly", "--yes"])
    assert result.exit_code == 1
    assert "credits" in result.output


def test_artifacts_reports_an_empty_library_honestly():
    FakeDriver.surface_cards = {"artifacts": []}
    FakeDriver.surface_text = {"artifacts": "No artifacts yet"}
    result = runner.invoke(cli.app, ["artifacts", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["count"] == 0
