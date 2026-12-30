"""Harness tests. Unity, adb and dotnet are real child processes, but fakes: the harness is
exercised exactly as in production, including argument passing through paths with spaces."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from navig_unity.harness import cli, device, unity
from navig_unity.harness.core import Report, load_context, read_json, redact

FAKES = Path(__file__).parent / "fakes"
REAL_REPO = Path(__file__).resolve().parents[3]
REAL_CONFIG = REAL_REPO / "apps" / "presence" / "presence.config.json"
QUEST = "2G0YC1ZF8B02XY  device product:eureka model:Quest_3 device:eureka transport_id:3"
QUEST_2 = "1WMHH000000001  device product:eureka model:Quest_3 device:eureka transport_id:5"
TABLET = "R52R400YKGK  device product:gts7xlwifieea model:SM_T970 device:gts7xlwifi transport_id:1"
SERIAL = "2G0YC1ZF8B02XY"


class HarnessCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="presence harness test "))   # a path with spaces, on purpose
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo with spaces"
        project = self.repo / "apps" / "presence" / "unity"
        (project / "Assets" / "Presence").mkdir(parents=True)
        (project / "Packages").mkdir()
        (project / "ProjectSettings").mkdir()
        (project / "Assets" / "Presence" / "Orb.cs").write_text("class Orb {}\n", encoding="utf-8")
        (project / "Packages" / "manifest.json").write_text('{"dependencies":{}}', encoding="utf-8")
        (self.repo / "plugins" / "navig-unity" / "navig_unity").mkdir(parents=True)
        (self.repo / "plugins" / "navig-unity" / "navig_unity" / "x.py").write_text("# host\n", encoding="utf-8")
        config = json.loads(REAL_CONFIG.read_text(encoding="utf-8"))
        config.pop("contracts")
        config.pop("assets", None)   # the fake project fetches no art; test_assets.py covers that step
        config["timeouts_s"].update(unity_build=3, smoke=1)
        config["smoke"]["stable_s"] = 0
        (self.repo / "apps" / "presence" / "presence.config.json").write_text(json.dumps(config), encoding="utf-8")

        self.unity_calls = self.tmp / "unity calls.jsonl"
        self.adb_calls = self.tmp / "adb calls.log"
        self.adb_state = self.tmp / "adb state.json"
        self.set_adb(devices=[QUEST], milestones=["boot", "world_loaded", "dispatcher_ready", "xr_ready"])
        py = sys.executable
        self.env = dict(os.environ)
        self.env.update(
            PRESENCE_UNITY_CMD=json.dumps([py, str(FAKES / "fake_unity.py")]),
            PRESENCE_ADB_CMD=json.dumps([py, str(FAKES / "fake_adb.py")]),
            PRESENCE_DOTNET_CMD=json.dumps([py, str(FAKES / "fake_dotnet.py")]),
            FAKE_UNITY_CALLS=str(self.unity_calls), FAKE_ADB_CALLS=str(self.adb_calls), FAKE_ADB_STATE=str(self.adb_state),
            PRESENCE_FAST_POLL="1", NAVIG_BRAIN_LINK_FILE=str(self.tmp / "no-link.json"),
            NAVIG_UNITY_CLI=str(self.tmp / "no-unity-cli"))   # never the real toolchain of this machine
        for key in ("FAKE_UNITY_MODE", "FAKE_DOTNET_MODE", "PRESENCE_DEV_DIR"):
            self.env.pop(key, None)
        self.ctx = load_context(self.repo / "apps" / "presence" / "presence.config.json", self.env)

    # -- helpers --

    def set_adb(self, **changes):
        state = read_json(self.adb_state) or {}
        state.update(changes)
        self.adb_state.write_text(json.dumps(state), encoding="utf-8")

    def mode(self, unity_mode=None, dotnet_mode=None):
        for key, value in (("FAKE_UNITY_MODE", unity_mode), ("FAKE_DOTNET_MODE", dotnet_mode)):
            if value is None:
                self.ctx.env.pop(key, None)
            else:
                self.ctx.env[key] = value

    def call(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(list(argv), ctx=self.ctx)
        self.output = out.getvalue()
        self.latest = read_json(self.ctx.report_dir / "latest.json")
        return code

    def builds(self):
        if not self.unity_calls.exists():
            return []
        calls = [json.loads(line) for line in self.unity_calls.read_text(encoding="utf-8").splitlines()]
        return [c for c in calls if "-executeMethod" in c["argv"]]

    def adb_log(self):
        return self.adb_calls.read_text(encoding="utf-8") if self.adb_calls.exists() else ""

    def step(self, name):
        return next((s for s in self.latest["steps"] if s["name"] == name), None)

    @property
    def apk(self):
        return self.repo / ".dev" / "artifacts" / "presence" / "builds" / "dev" / "presence-dev.apk"


class BuildTests(HarnessCase):
    def test_a_good_build_is_verified_and_described(self):
        self.assertEqual(self.call("build"), 0, self.output)
        self.assertEqual(self.latest["status"], "passed")
        apk = self.latest["apk"]
        self.assertTrue(self.apk.is_file())
        self.assertEqual(apk["application_id"], "run.navig.presence")
        self.assertEqual(apk["abis"], ["arm64-v8a"])
        self.assertTrue(apk["development"])
        self.assertEqual(len(apk["sha256"]), 64)
        self.assertEqual(apk["build_id"], self.latest["run_id"])
        argv = self.builds()[0]["argv"]
        self.assertIn("-batchmode", argv)
        self.assertEqual(argv[argv.index("-buildTarget") + 1], "Android")
        self.assertEqual(argv[argv.index("-projectPath") + 1], str(self.ctx.project))
        self.assertEqual(argv[argv.index("-executeMethod") + 1], unity.DEFAULT_BUILD_METHOD)
        self.assertNotIn("install", self.adb_log())

    def test_a_compile_error_fails_with_the_error_as_the_first_failure(self):
        self.mode("compile_error")
        self.assertEqual(self.call("build", "--skip-unity-tests"), 1)
        failure = self.latest["first_failure"]
        self.assertEqual(failure["step"], "build")
        self.assertIn("error CS1002", failure["message"])
        self.assertIn("Orb.cs(12,34)", failure["message"])
        self.assertFalse(self.apk.exists())

    def test_a_nonzero_exit_without_a_verdict_fails(self):
        self.mode("fail_exit")
        self.assertEqual(self.call("build", "--skip-unity-tests"), 1)
        self.assertIn("without reporting on build", self.latest["first_failure"]["message"])

    def test_a_clean_exit_that_built_nothing_is_not_mistaken_for_the_previous_green_build(self):
        self.assertEqual(self.call("build"), 0)
        good = self.apk.read_bytes()
        self.mode("stale_green")
        self.assertEqual(self.call("build", "--force", "--skip-unity-tests"), 1, self.output)
        self.assertIn("without reporting on build", self.latest["first_failure"]["message"])
        self.assertEqual(self.apk.read_bytes(), good, "the last known good APK must survive a failed build")
        self.assertIsNotNone(unity.last_good_apk(self.ctx, "dev"))

    def test_cancelled_failed_missing_and_mislabelled_builds_all_fail(self):
        expected = {"cancelled": "cancelled", "build_failed": "failed", "no_output": "no APK", "wrong_abi": "arm64-v8a",
                    "wrong_app": "application id", "old_id": "build id", "release_flag": "development flag"}
        for mode, text in expected.items():
            with self.subTest(mode=mode):
                self.mode(mode)
                self.assertEqual(self.call("build", "--force", "--skip-unity-tests"), 1, self.output)
                self.assertIn(text, self.latest["first_failure"]["message"])
                self.assertFalse(self.apk.exists())
                self.assertFalse(self.apk.with_suffix(".building.apk").exists())

    def test_a_hung_editor_is_stopped_at_the_timeout(self):
        self.mode("hang")
        self.assertEqual(self.call("build", "--skip-unity-tests"), 1)
        self.assertIn("did not finish within 3 s", self.latest["first_failure"]["message"])
        self.assertLess(self.latest["timings_s"]["build"], 30)

    def test_zero_discovered_tests_is_never_green(self):
        self.mode("no_tests")
        self.assertEqual(self.call("build"), 1)
        self.assertEqual(self.latest["first_failure"]["step"], "unity-tests")
        self.assertIn("0 tests were discovered", self.latest["first_failure"]["message"])
        self.assertEqual(self.builds(), [])
        self.mode(None, "zero")
        self.assertEqual(self.call("build"), 1)
        self.assertEqual(self.latest["first_failure"]["step"], "core-tests")

    def test_failing_or_missing_test_results_stop_the_build(self):
        for unity_mode, dotnet_mode, step, text in (("test_fail", None, "unity-tests", "Suite.Case0"), ("no_results", None, "unity-tests", "no result file"),
                                                    (None, "fail", "core-tests", "T0"), (None, "compile", "core-tests", "CS0246")):
            with self.subTest(step=step, text=text):
                self.mode(unity_mode, dotnet_mode)
                self.assertEqual(self.call("build"), 1)
                self.assertEqual(self.latest["first_failure"]["step"], step)
                self.assertIn(text, self.latest["first_failure"]["message"])
                self.assertEqual(self.builds(), [])

    def test_unchanged_inputs_reuse_the_verified_apk_and_force_rebuilds(self):
        self.assertEqual(self.call("build"), 0)
        self.assertEqual(self.call("build"), 0)
        self.assertEqual(self.step("build")["status"], "skipped")
        self.assertEqual(len(self.builds()), 1)
        self.assertEqual(self.call("build", "--force"), 0)
        self.assertEqual(len(self.builds()), 2)
        (self.ctx.project / "Assets" / "Presence" / "Orb.cs").write_text("class Orb { int x; }\n", encoding="utf-8")
        self.assertEqual(self.call("build"), 0)
        self.assertEqual(len(self.builds()), 3)
        # A tampered APK is not "the verified one" any more.
        self.apk.write_bytes(b"corrupt")
        self.assertIsNone(unity.last_good_apk(self.ctx, "dev"))

    def test_missing_editor_blocks_with_an_exact_recovery_step(self):
        self.ctx.env.pop("PRESENCE_UNITY_CMD")
        self.ctx.env.update(ProgramFiles=str(self.tmp / "pf"), APPDATA=str(self.tmp / "appdata"), ProgramW6432=str(self.tmp / "pf"))
        original = unity.hub_roots
        unity.hub_roots = lambda env: [self.tmp / "pf" / "Unity" / "Hub" / "Editor"]
        self.addCleanup(setattr, unity, "hub_roots", original)
        other = self.tmp / "pf" / "Unity" / "Hub" / "Editor" / "2022.3.1f1" / "Editor"
        other.mkdir(parents=True)
        (other / ("Unity.exe" if os.name == "nt" else "Unity")).write_text("", encoding="utf-8")
        self.assertEqual(self.call("build"), 4)
        failure = self.latest["first_failure"]
        self.assertEqual(failure["status"], "blocked")
        self.assertIn("6000.3.30f1 is not installed", failure["message"])
        self.assertIn("2022.3.1f1", failure["hint"])
        self.assertIn("Android Build Support", failure["hint"])


class WorkspaceTests(HarnessCase):
    def test_an_open_editor_gets_a_mirror_that_includes_uncommitted_work(self):
        original = unity.project_locked
        unity.project_locked = lambda project: True
        self.addCleanup(setattr, unity, "project_locked", original)
        project = self.ctx.project
        (project / "Library").mkdir()
        (project / "Library" / "cache.bin").write_text("x", encoding="utf-8")
        (project / "Assets" / "New Uncommitted.cs").write_text("class Fresh {}\n", encoding="utf-8")
        self.assertEqual(self.call("build"), 0, self.output)
        mirror = self.ctx.state_dir / "build-workspace" / "unity"
        argv = self.builds()[0]["argv"]
        self.assertEqual(argv[argv.index("-projectPath") + 1], str(mirror))
        self.assertTrue((mirror / "Assets" / "New Uncommitted.cs").is_file())
        self.assertFalse((mirror / "Library").exists(), "the editor's Library is never copied")

        (project / "Assets" / "New Uncommitted.cs").unlink()
        (project / "Assets" / "Presence" / "Orb.cs").write_text("class Orb { /* edited */ }\n", encoding="utf-8")
        self.assertEqual(self.call("build"), 0)
        self.assertFalse((mirror / "Assets" / "New Uncommitted.cs").exists())
        self.assertIn("edited", (mirror / "Assets" / "Presence" / "Orb.cs").read_text(encoding="utf-8"))
        self.assertTrue((project / "Library" / "cache.bin").is_file(), "the real project is only read")

    @unittest.skipUnless(os.name == "nt", "Unity holds the lockfile without sharing on Windows")
    def test_a_lockfile_held_by_another_process_is_detected_and_a_stale_one_is_not(self):
        import ctypes
        from ctypes import wintypes
        lock = self.ctx.project / "Temp" / "UnityLockfile"
        lock.parent.mkdir()
        lock.write_text("", encoding="utf-8")
        self.assertFalse(unity.project_locked(self.ctx.project), "a leftover lockfile nobody holds")
        create = ctypes.windll.kernel32.CreateFileW
        create.restype = wintypes.HANDLE
        handle = create(str(lock), 0xC0000000, 0, None, 3, 0x80, None)   # read/write, share nothing
        self.assertNotEqual(handle, wintypes.HANDLE(-1).value)
        try:
            self.assertTrue(unity.project_locked(self.ctx.project))
        finally:
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(handle))


class DeviceTests(HarnessCase):
    def test_run_goes_test_build_install_launch_smoke_and_remembers_the_headset(self):
        self.assertEqual(self.call("run", "--serial", SERIAL), 0, self.output)
        self.assertEqual([s["name"] for s in self.latest["steps"]], ["core-tests", "unity-tests", "build", "install", "launch", "smoke"])
        self.assertEqual(self.ctx.local()["serial"], SERIAL)
        log = self.adb_log()
        self.assertIn(f"-s {SERIAL} install -r ", log)
        self.assertIn("--es presence_nonce ", log)
        self.assertEqual(self.call("run"), 0, "the serial is not asked for again")
        for forbidden in ("uninstall", "pm clear", "install -r -d", "reboot", "root"):
            self.assertNotIn(forbidden, log)

    def test_nothing_is_deployed_after_a_failed_build_or_failed_tests(self):
        for unity_mode, dotnet_mode in (("compile_error", None), ("test_fail", None), (None, "fail"), ("wrong_abi", None)):
            with self.subTest(unity=unity_mode, dotnet=dotnet_mode):
                self.mode(unity_mode, dotnet_mode)
                self.assertNotEqual(self.call("run", "--serial", SERIAL, "--force"), 0)
                self.assertNotIn("install", self.adb_log())
                self.assertNotIn("am start", self.adb_log())

    def test_ambiguous_missing_unauthorised_and_wrong_devices_are_refused(self):
        cases = (([QUEST, QUEST_2], "more than one Quest"), ([TABLET], "no Quest headset"), ([], "no Quest headset"),
                 ([QUEST.replace("  device ", "  unauthorized ")], "has not authorised"))
        for devices, text in cases:
            with self.subTest(text=text):
                self.set_adb(devices=devices)
                with self.assertRaises(Exception) as caught:
                    device.select_device(self.ctx, None)
                self.assertIn(text, str(caught.exception))
        self.set_adb(devices=[QUEST, TABLET])
        self.assertEqual(device.select_device(self.ctx, None)["serial"], SERIAL)
        with self.assertRaises(Exception) as caught:
            device.select_device(self.ctx, "R52R400YKGK")
        self.assertIn("is not a Quest", str(caught.exception))

    def test_without_a_headset_the_apk_is_still_built_and_nothing_is_deployed(self):
        self.set_adb(devices=[TABLET])
        self.assertEqual(self.call("run"), 0, self.output)
        self.assertEqual(self.step("build")["status"], "passed")
        self.assertEqual(self.step("deploy")["status"], "skipped")
        self.assertNotIn("install", self.adb_log())

    def test_devices_select_persists_and_forget_clears(self):
        self.set_adb(devices=[QUEST, QUEST_2])
        self.assertEqual(self.call("devices"), 0)
        self.assertIn("no headset remembered", self.output)
        self.assertEqual(self.call("devices", "--select", "1WMHH000000001"), 0)
        self.assertEqual(self.ctx.local()["serial"], "1WMHH000000001")
        self.assertEqual(device.select_device(self.ctx, None)["serial"], "1WMHH000000001")
        self.assertEqual(self.call("devices", "--select", "nope"), 4)
        self.assertEqual(self.call("devices", "--forget"), 0)
        self.assertIsNone(self.ctx.local()["serial"])

    def test_an_install_that_loses_its_connection_is_retried_and_an_explained_failure_is_not(self):
        self.set_adb(install_drops=2)
        self.assertEqual(self.call("run", "--serial", SERIAL), 0, self.output)
        self.assertEqual(self.adb_log().count(" install -r "), 3)
        self.assertIn("wait-for-device", self.adb_log())

        self.adb_calls.unlink()
        self.set_adb(install_drops=9)
        self.assertEqual(self.call("run", "--serial", SERIAL), 1)
        self.assertIn("after 3 attempts", self.latest["first_failure"]["message"])
        self.assertEqual(self.adb_log().count(" install -r "), 3, "bounded")
        self.assertNotIn("am start", self.adb_log())

        self.adb_calls.unlink()
        self.set_adb(install_drops=0, install="Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]")
        self.assertEqual(self.call("run", "--serial", SERIAL), 4)
        self.assertEqual(self.adb_log().count(" install -r "), 1, "a real refusal is not retried")

    def test_a_headset_briefly_missing_after_the_build_is_waited_for(self):
        self.ctx.save_local(serial=SERIAL)
        self.set_adb(list_empty=2)
        self.assertEqual(self.call("run"), 0, self.output)
        self.assertIn(f"-s {SERIAL} install -r ", self.adb_log())
        self.set_adb(list_empty=50)
        self.assertEqual(self.call("run", "--force"), 4, "still gone after looking again: blocked, not failed")
        self.assertIn("is not connected", self.latest["first_failure"]["message"])

    def test_a_signing_mismatch_is_reported_and_nothing_is_uninstalled(self):
        self.set_adb(install="adb: failed to install: Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: signatures do not match]")
        self.assertEqual(self.call("run", "--serial", SERIAL), 4)
        self.assertEqual(self.latest["first_failure"]["step"], "install")
        self.assertIn("nothing was removed", self.latest["first_failure"]["hint"])
        self.assertNotIn("uninstall", self.adb_log())
        self.assertNotIn("am start", self.adb_log())


class SmokeTests(HarnessCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.call("build"), 0)
        self.set_adb(build_id=self.latest["apk"]["build_id"])

    def test_matching_milestones_pass_and_the_log_is_redacted(self):
        self.assertEqual(self.call("smoke", "--serial", SERIAL), 0, self.output)
        self.assertEqual(sorted(self.latest["smoke"]["milestones"]), ["boot", "dispatcher_ready", "world_loaded", "xr_ready"])
        logcat = Path(self.step("smoke")["log"]).read_text(encoding="utf-8")
        self.assertNotIn("abcdefghij1234567890", logcat)
        self.assertIn("[redacted]", logcat)

    def test_milestones_from_an_earlier_launch_do_not_count(self):
        self.set_adb(stale_nonce=True)
        self.assertEqual(self.call("smoke", "--serial", SERIAL), 1)
        self.assertIn("no 'boot' milestone for this launch", self.latest["first_failure"]["message"])

    def test_a_sleeping_headset_is_partial_never_success(self):
        self.set_adb(milestones=["boot", "world_loaded", "dispatcher_ready"], awake=False)
        self.assertEqual(self.call("smoke", "--serial", SERIAL), 3)
        self.assertEqual(self.latest["status"], "partial")
        self.assertIn("asleep", self.step("smoke")["detail"])

    def test_an_app_paused_by_a_sleeping_headset_is_blocked_not_failed(self):
        self.set_adb(milestones=[], awake=False)
        self.assertEqual(self.call("smoke", "--serial", SERIAL), 4)
        self.assertEqual(self.latest["status"], "blocked")
        self.assertIn("asleep", self.latest["first_failure"]["message"])
        self.set_adb(milestones=[], awake=True)
        self.assertEqual(self.call("smoke", "--serial", SERIAL), 1, "awake and silent is a real failure")

    def test_a_missing_permission_is_blocked_with_the_apps_own_explanation(self):
        self.set_adb(not_ok=["xr_ready"])
        self.assertEqual(self.call("smoke", "--serial", SERIAL), 4)
        self.assertIn("microphone permission", self.latest["first_failure"]["message"])

    def test_a_crash_or_the_wrong_build_fails(self):
        self.set_adb(fatal=True)
        self.assertEqual(self.call("smoke", "--serial", SERIAL), 1)
        self.assertIn("FATAL EXCEPTION", self.latest["first_failure"]["message"])
        self.set_adb(fatal=False, build_id="some-other-build")
        self.assertEqual(self.call("smoke", "--serial", SERIAL), 1)
        self.assertIn("not the one just installed", self.latest["first_failure"]["message"])

    def test_smoke_without_a_build_or_a_headset_is_blocked(self):
        self.set_adb(devices=[])
        self.assertEqual(self.call("smoke", "--serial", SERIAL), 4)
        self.apk.unlink()
        self.assertEqual(self.call("smoke"), 4)
        self.assertIn("no verified APK", self.latest["first_failure"]["message"])


class QueueTests(unittest.TestCase):
    def test_a_burst_of_saves_becomes_one_job_after_the_quiet_period(self):
        queue = cli.ChangeQueue(1.5)
        for t in (0.0, 0.4, 0.9, 1.3):
            queue.on_change("apk", t)
            self.assertIsNone(queue.next_job(t))
        self.assertIsNone(queue.next_job(2.7))
        self.assertEqual(queue.next_job(2.9), "apk")
        self.assertIsNone(queue.next_job(10.0), "nothing new happened")

    def test_edits_during_a_job_collapse_into_exactly_one_trailing_job(self):
        queue = cli.ChangeQueue(1.0)
        queue.on_change("apk", 0.0)
        self.assertEqual(queue.next_job(1.0), "apk")
        for t in (2.0, 3.0, 4.0):
            queue.on_change("host", t)
            self.assertIsNone(queue.next_job(t + 5), "jobs never overlap")
        queue.on_change("apk", 4.5)
        queue.on_change("host", 4.6)
        queue.job_finished()
        self.assertEqual(queue.next_job(6.0), "apk", "an APK change outranks a host-only one")
        queue.job_finished()
        self.assertIsNone(queue.next_job(60.0))


class WatchTests(HarnessCase):
    def watch(self, script, *extra, cycles=None):
        """Runs the watch loop; script maps a cycle number to an action performed between scans."""
        now = [0.0]
        count = [0]

        def sleep(_):
            count[0] += 1
            now[0] += 2.0
            action = script.get(count[0])
            if action:
                action()

        args = argparse.Namespace(profile="dev", serial=None, force=False, build_only="--build-only" in extra)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_watch(self.ctx, args, sleep=sleep, clock=lambda: now[0], max_cycles=cycles or max(script, default=0) + 3)
        self.output = out.getvalue()

    def write(self, rel, text):
        def action():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return action

    def test_a_source_edit_triggers_a_new_build_and_generated_files_do_not(self):
        self.watch({
            2: self.write("apps/presence/unity/Library/ShaderCache/x.bin", "generated"),
            3: self.write("apps/presence/unity/Temp/y.tmp", "generated"),
            4: self.write("apps/presence/unity/Assets/StreamingAssets/PresenceBuildInfo.json", "{}"),
            5: self.write(".dev/artifacts/presence/z.log", "output"),
        }, "--build-only", cycles=9)
        self.assertEqual(len(self.builds()), 1, "only the initial build: " + self.output)

        self.watch({2: self.write("apps/presence/unity/Assets/Presence/Orb.cs", "class Orb { int edited; }\n")}, "--build-only", cycles=6)
        self.assertEqual(len(self.builds()), 2, self.output)
        self.assertIn("changed: apps/presence/unity/Assets/Presence/Orb.cs -> apk", self.output)

    def test_a_host_only_edit_runs_host_tests_without_rebuilding_the_apk(self):
        ran = []
        original = cli.harness_tests
        cli.harness_tests = lambda ctx, report: ran.append(1) or True
        cli_contracts = cli.contract_checks
        cli.contract_checks = lambda ctx, report: True
        self.addCleanup(setattr, cli, "harness_tests", original)
        self.addCleanup(setattr, cli, "contract_checks", cli_contracts)
        self.watch({2: self.write("plugins/navig-unity/navig_unity/x.py", "# edited\n")}, "--build-only", cycles=6)
        self.assertEqual(len(self.builds()), 1)
        self.assertEqual(len(ran), 1)
        self.assertIn("-> host", self.output)

    def test_a_save_burst_builds_once(self):
        def edit(n):
            return self.write("apps/presence/unity/Assets/Presence/Orb.cs", f"class Orb {{ int v{n}; }}\n")

        self.ctx.config["watch"]["debounce_s"] = 5.0   # three saves 2 s apart are one burst
        self.watch({2: edit(1), 3: edit(2), 4: edit(3)}, "--build-only", cycles=12)
        self.assertEqual(len(self.builds()), 2, self.output)

    def test_watch_deploys_and_resumes_on_the_same_headset_after_a_disconnect(self):
        self.ctx.save_local(serial=SERIAL)
        self.set_adb(devices=[])
        self.watch({3: lambda: self.set_adb(devices=[QUEST_2]), 5: lambda: self.set_adb(devices=[QUEST_2, QUEST])}, cycles=9)
        log = self.adb_log()
        self.assertIn("keeping verified build", self.output)
        self.assertEqual(log.count(" install -r "), 1, log)
        self.assertIn(f"-s {SERIAL} install -r ", log)
        self.assertNotIn("-s 1WMHH000000001 install", log, "a different headset is never used instead")
        self.assertEqual(len(self.builds()), 1)

    def test_build_only_never_touches_a_device(self):
        self.watch({}, "--build-only", cycles=4)
        self.assertEqual(self.adb_log(), "")


class ReportTests(HarnessCase):
    def test_diagnose_explains_the_first_failure_with_the_log_excerpt(self):
        self.mode("compile_error")
        self.call("build", "--skip-unity-tests")
        self.assertEqual(self.call("diagnose", "--last"), 1)
        self.assertIn("first actionable failure: build", self.output)
        self.assertIn("error CS1002", self.output)
        self.mode()
        self.call("build", "--force")
        self.assertEqual(self.call("diagnose"), 0)
        self.assertIn("no failure in the last run", self.output)

    def test_latest_json_is_machine_readable_and_redacted(self):
        report = Report(self.ctx, "t")
        with contextlib.redirect_stdout(io.StringIO()):
            report.step("x", "failed", 1.0, 'Authorization: Bearer abcdefghij1234567890 {"deviceToken":"hunter2-secret"}', "do this")
            report.finish()
        latest = read_json(self.ctx.report_dir / "latest.json")
        text = json.dumps(latest)
        self.assertNotIn("abcdefghij1234567890", text)
        self.assertNotIn("hunter2-secret", text)
        self.assertEqual(latest["first_failure"]["hint"], "do this")
        self.assertEqual(redact("plain text stays"), "plain text stays")

    def test_doctor_separates_build_readiness_from_device_and_host(self):
        self.set_adb(devices=[TABLET])
        self.assertEqual(self.call("doctor"), 0, self.output)
        self.assertTrue(self.latest["groups"]["local build"])
        self.assertFalse(self.latest["groups"]["device"])
        self.assertIn("no Quest headset", self.output)


class RealTreeTests(unittest.TestCase):
    """Checks against the real repository rather than a fixture."""

    def test_the_tool_schema_matches_the_dispatcher_and_metas_are_consistent(self):
        ctx = load_context(REAL_CONFIG)
        ctx.report_dir = Path(tempfile.mkdtemp(prefix="presence-report-"))
        self.addCleanup(shutil.rmtree, ctx.report_dir, ignore_errors=True)
        report = Report(ctx, "contracts")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            ok = cli.contract_checks(ctx, report)
        self.assertTrue(ok, out.getvalue())
        self.assertGreaterEqual(len(ctx.config["contracts"]["vocabulary"]), 4, "shapes, materials, modes and themes are all compared")

    def test_a_word_the_code_accepts_and_the_schema_does_not_list_fails_the_contract_check(self):
        ctx = load_context(REAL_CONFIG)
        ctx.report_dir = Path(tempfile.mkdtemp(prefix="presence-report-"))
        self.addCleanup(shutil.rmtree, ctx.report_dir, ignore_errors=True)
        schema = json.loads((ctx.repo / ctx.config["contracts"]["schema"]).read_text(encoding="utf-8"))
        schema["$defs"]["theme"]["enum"].remove("forest_night")
        schema["$defs"]["shape"]["enum"].append("dragon")
        edited = ctx.report_dir / "schema.json"
        edited.write_text(json.dumps(schema), encoding="utf-8")
        ctx.config["contracts"] = dict(ctx.config["contracts"], schema=str(edited))
        problems = cli.vocabulary_problems(ctx, ctx.config["contracts"], schema)
        self.assertEqual(len(problems), 2, problems)
        self.assertIn("forest_night", " ".join(problems))
        self.assertIn("dragon", " ".join(problems))
        report = Report(ctx, "contracts")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(cli.contract_checks(ctx, report))

    @unittest.skipUnless(shutil.which("dotnet"), "needs the .NET SDK")
    def test_the_presence_core_suite_passes_with_the_real_dotnet(self):
        """The engine-free C# core (world model, dispatcher, the two-cube replay) through the
        harness's own step, so those tests run wherever this plugin's tests run."""
        ctx = load_context(REAL_CONFIG)
        ctx.report_dir = Path(tempfile.mkdtemp(prefix="presence-report-"))
        self.addCleanup(shutil.rmtree, ctx.report_dir, ignore_errors=True)
        report = Report(ctx, "core")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            ok = unity.run_core_tests(ctx, report)
        self.assertTrue(ok, out.getvalue())
        step = report.data["steps"][-1]
        self.assertRegex(step["detail"], r"^\d\d+ passed, 0 failed")

    def test_generated_folders_and_the_build_stamp_are_not_watched(self):
        ctx = load_context(REAL_CONFIG)
        watched = cli.scan(ctx, ctx.config["watch"]["apk_inputs"])
        self.assertGreater(len(watched), 10)
        for path in watched:
            parts = path.split("/")
            self.assertFalse({"Library", "Temp", "Logs", "obj", "bin"} & set(parts), path)
            self.assertNotEqual(parts[-1], "PresenceBuildInfo.json")


if __name__ == "__main__":
    unittest.main()
