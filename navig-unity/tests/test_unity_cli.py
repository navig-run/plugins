"""The `navig unity` command surface, the Unity CLI wrapper and config discovery."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from typer.testing import CliRunner

from navig_unity import toolchain
from navig_unity.commands.unity import app
from navig_unity.harness.core import HarnessError, find_config, load_context

FAKES = Path(__file__).parent / "fakes"
REAL_CONFIG = Path(__file__).resolve().parents[3] / "apps" / "presence" / "presence.config.json"
QUEST = "2G0YC1ZF8B02XY  device product:eureka model:Quest_3 device:eureka transport_id:3"
TABLET = "R52R400YKGK  device product:gts7xlwifieea model:SM_T970 device:gts7xlwifi transport_id:1"
EDITOR = {"version": "6000.3.30f1", "location": "C:/Unity/6000.3.30f1/Editor/Unity.exe", "modules": "Android, Android SDK & NDK Tools, OpenJDK",
          "moduleNames": ["Android", "Android SDK & NDK Tools", "OpenJDK"]}


class CliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="navig unity cli "))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "game"
        (self.repo / "unity" / "Assets").mkdir(parents=True)
        (self.repo / "unity" / "Packages").mkdir()
        (self.repo / "unity" / "Packages" / "manifest.json").write_text('{"dependencies":{}}', encoding="utf-8")
        config = json.loads(REAL_CONFIG.read_text(encoding="utf-8"))
        for key in ("contracts", "dotnet_tests", "root"):
            config.pop(key)
        config.update(name="game", project_path="unity")
        self.config = self.repo / "navig-unity.json"
        self.config.write_text(json.dumps(config), encoding="utf-8")

        self.cli_state = self.tmp / "unity cli.json"
        self.cli_calls = self.tmp / "unity cli calls.log"
        self.adb_state = self.tmp / "adb.json"
        self.set_cli(editors=[], licenses=[], email=None)
        self.adb_state.write_text(json.dumps({"devices": [QUEST, TABLET]}), encoding="utf-8")
        py = sys.executable
        env = {
            "NAVIG_UNITY_CLI": json.dumps([py, str(FAKES / "fake_unity_cli.py")]),
            "FAKE_UNITY_CLI_STATE": str(self.cli_state), "FAKE_UNITY_CLI_CALLS": str(self.cli_calls),
            "PRESENCE_ADB_CMD": json.dumps([py, str(FAKES / "fake_adb.py")]),
            "PRESENCE_DOTNET_CMD": json.dumps([py, str(FAKES / "fake_dotnet.py")]),
            "FAKE_ADB_STATE": str(self.adb_state), "FAKE_ADB_CALLS": str(self.tmp / "adb calls.log"),
            "NAVIG_BRAIN_LINK_FILE": str(self.tmp / "no-link.json"), "NAVIG_INVOCATION_CWD": str(self.repo),
            "ProgramFiles": str(self.tmp / "pf"), "ProgramW6432": str(self.tmp / "pf"), "APPDATA": str(self.tmp / "appdata"),
            "ProgramData": str(self.tmp / "pd"), "LOCALAPPDATA": str(self.tmp / "lad"), "COLUMNS": "200",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("PRESENCE_UNITY_CMD", "NAVIG_UNITY_CONFIG", "PRESENCE_DEV_DIR"):
            os.environ.pop(key, None)
        self.runner = CliRunner()

    def set_cli(self, **state):
        self.cli_state.write_text(json.dumps(state), encoding="utf-8")

    def invoke(self, *args):
        return self.runner.invoke(app, list(args))


class ToolchainTests(CliCase):
    def test_status_reports_each_missing_part_with_its_next_step(self):
        result = self.invoke("status")
        self.assertEqual(result.exit_code, 4, result.output)
        for text in ("unity auth login", "unity license activate --personal", "navig unity install", "6000.3.30f1"):
            self.assertIn(text, result.output)

    def test_a_narrow_terminal_never_cuts_a_command_the_operator_must_run(self):
        self.set_cli(editors=[], licenses=[], email=None)
        for width in ("80", "120"):
            os.environ["COLUMNS"] = width
            flat = " ".join(self.invoke("status").output.split())
            for text in ("unity auth login", "unity license activate --personal --accept-eula", "navig unity install", "none active"):
                self.assertIn(text, flat, f"at {width} columns")

    def test_status_is_ready_only_with_the_pinned_editor_and_a_licence(self):
        self.set_cli(editors=[dict(EDITOR, version="2022.3.1f1")], licenses=[{"name": "Unity Personal"}], email="dev@example.com")
        self.assertEqual(self.invoke("status").exit_code, 4, "another editor is not the pinned one")
        self.set_cli(editors=[EDITOR], licenses=[], email="dev@example.com")
        self.assertEqual(self.invoke("status").exit_code, 4, "an editor without a licence cannot build")
        self.set_cli(editors=[EDITOR], licenses=[{"name": "Unity Personal"}], email="dev@example.com")
        result = self.invoke("status", "--json")
        self.assertEqual(result.exit_code, 0, result.output)
        payload = json.loads(result.output)
        self.assertTrue(payload["ready"])
        self.assertEqual(payload["account"], {"signed_in": True, "email": "dev@example.com"})

    def test_a_missing_or_broken_cli_is_explained_not_crashed_on(self):
        os.environ["NAVIG_UNITY_CLI"] = str(self.tmp / "nope.exe")
        result = self.invoke("editors")
        self.assertEqual(result.exit_code, 4)
        self.assertIn("Unity CLI is not installed", result.output)
        self.assertIn("unity.com/install", result.output)
        os.environ["NAVIG_UNITY_CLI"] = json.dumps([sys.executable, str(FAKES / "fake_unity_cli.py")])
        self.set_cli(garbage=True)
        with self.assertRaises(toolchain.ToolchainError):
            toolchain.editors()
        self.assertIsNone(toolchain.editor_executable("6000.3.30f1"))

    def test_editors_lists_what_is_installed(self):
        self.set_cli(editors=[EDITOR, {"version": "6000.0.1f1", "location": "D:/U", "modules": "Android SDK & NDK Tools", "moduleNames": ["Android SDK & NDK Tools"]}])
        result = self.invoke("editors")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("6000.3.30f1", result.output)
        self.assertIn("6000.0.1f1", result.output)
        self.assertEqual(len(json.loads(self.invoke("editors", "--json").output)["editors"]), 2)
        rows = {line.split()[0]: line for line in result.output.splitlines() if line.strip().startswith("6000.")}
        self.assertIn("yes", rows["6000.3.30f1"])
        self.assertIn("no", rows["6000.0.1f1"], "the SDK tools alone are not Android Build Support")
        self.assertTrue(toolchain.has_android({"modules": "OpenJDK, Android"}))
        self.assertFalse(toolchain.has_android({"modules": [{"id": "android"}]}), "an unknown shape is not guessed at")

    def test_install_shows_the_command_and_downloads_nothing_without_yes(self):
        result = self.invoke("install")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("unity install 6000.3.30f1 --changeset 2fdaaa454674 --module android", result.output)
        self.assertIn("Nothing was installed", result.output)
        calls = self.cli_calls.read_text(encoding="utf-8") if self.cli_calls.exists() else ""
        self.assertNotIn("install", calls)

        result = self.invoke("install", "--yes")
        self.assertEqual(result.exit_code, 0, result.output)
        calls = self.cli_calls.read_text(encoding="utf-8")
        self.assertIn("install 6000.3.30f1 --changeset 2fdaaa454674 --module android --module android-sdk-ndk-tools --module android-open-jdk", calls)
        self.assertNotIn("auth login", calls)
        self.assertNotIn("license activate", calls)

        self.set_cli(install_exit=7)
        self.assertEqual(self.invoke("install", "--yes").exit_code, 1)

    def test_the_harness_finds_an_editor_the_unity_cli_installed_elsewhere(self):
        exe = self.tmp / "elsewhere" / "6000.3.30f1" / "Editor" / "Unity.exe"
        exe.parent.mkdir(parents=True)
        exe.write_text("", encoding="utf-8")
        self.set_cli(editors=[dict(EDITOR, location=str(exe.parent.parent))])
        from navig_unity.harness import unity
        found = unity.find_editor(load_context(self.config))
        self.assertEqual(found["source"], "Unity CLI")
        self.assertEqual(found["command"], [str(exe)])


class ProjectTests(CliCase):
    def test_doctor_shows_a_table_and_exits_by_local_build_readiness(self):
        result = self.invoke("doctor")
        self.assertEqual(result.exit_code, 4, result.output)
        self.assertIn("Unity 6000.3.30f1 is not installed", result.output)
        self.assertIn("navig unity install", result.output)
        self.assertIn("2G0YC1ZF8B02XY", result.output)
        report = json.loads(self.invoke("doctor", "--json").output)
        self.assertFalse(report["groups"]["local build"])
        self.assertTrue(report["groups"]["device"])

    def test_devices_lists_selects_and_forgets(self):
        result = self.invoke("devices")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("navig unity devices --select 2G0YC1ZF8B02XY", result.output)
        self.assertIn("not a headset", result.output)
        self.assertEqual(self.invoke("devices", "--select", "2G0YC1ZF8B02XY").exit_code, 0)
        listed = json.loads(self.invoke("devices", "--json").output)
        self.assertEqual(listed["remembered"], "2G0YC1ZF8B02XY")
        self.assertEqual(self.invoke("devices", "--select", "R52R400YKGK").exit_code, 4, "a tablet is not a headset")
        self.assertEqual(self.invoke("devices", "--forget").exit_code, 0)
        self.assertIsNone(json.loads(self.invoke("devices", "--json").output)["remembered"])

    def test_build_without_an_editor_is_blocked_and_says_how_to_get_one(self):
        result = self.invoke("build", "--json")
        self.assertEqual(result.exit_code, 4, result.output)
        report = json.loads(result.output)
        self.assertEqual(report["first_failure"]["step"], "unity")
        self.assertIn("navig unity install", report["first_failure"]["hint"])

    def test_every_documented_verb_exists(self):
        result = self.invoke("--help")
        for verb in ("status", "editors", "install", "doctor", "test", "verify", "build", "metas", "diagnose",
                     "devices", "run", "watch", "smoke", "pair"):
            self.assertIn(verb, result.output)
            self.assertEqual(self.invoke(verb, "--help").exit_code, 0, verb)


class ConfigTests(CliCase):
    def test_the_config_is_found_from_where_the_operator_stands_not_the_process_cwd(self):
        deep = self.repo / "unity" / "Assets"
        self.assertEqual(find_config(deep), self.config)
        elsewhere = self.tmp / "space"
        elsewhere.mkdir()
        with mock.patch.object(Path, "cwd", return_value=elsewhere):
            os.environ["NAVIG_INVOCATION_CWD"] = str(deep)
            self.assertEqual(load_context().project, self.repo / "unity")
            os.environ["NAVIG_INVOCATION_CWD"] = str(elsewhere)
            with self.assertRaises(HarnessError) as caught:
                load_context()
            self.assertIn("navig-unity.json", caught.exception.hint)
            # A relative --config is relative to the operator, too.
            os.environ["NAVIG_INVOCATION_CWD"] = str(self.repo.parent)
            self.assertEqual(load_context("game/navig-unity.json").repo, self.repo)

    def test_a_monorepo_app_config_is_found_from_the_repository_root(self):
        mono = self.tmp / "mono"
        (mono / "apps" / "thing").mkdir(parents=True)
        shutil.copy(REAL_CONFIG, mono / "apps" / "thing" / "presence.config.json")
        ctx = load_context(mono)
        self.assertEqual(ctx.repo, mono)
        self.assertEqual(ctx.project, mono / "apps" / "presence" / "unity")
        self.assertEqual(ctx.report_dir, mono / ".dev" / "reports" / "presence")

    def test_the_real_presence_project_resolves(self):
        ctx = load_context(REAL_CONFIG)
        self.assertTrue((ctx.project / "Packages" / "manifest.json").is_file())
        self.assertEqual(ctx.config["unity_changeset"], "2fdaaa454674")


if __name__ == "__main__":
    unittest.main()
