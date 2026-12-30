"""The assets step: pinned third-party art is fetched once, verified, and never trusted blindly."""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from unittest import mock

from navig_unity.harness import assets, cli
from navig_unity.harness.core import HarnessError

from .test_harness import HarnessCase


class AssetsCase(HarnessCase):
    def setUp(self):
        super().setUp()
        self.source = self.tmp / "source files"
        self.source.mkdir()
        self.lock_path = self.repo / "apps" / "presence" / "contracts" / "assets.lock.json"
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.root = self.repo / "apps" / "presence" / "unity" / "Assets" / "PresenceAssets"
        self.ctx.config["assets"] = {
            "lock": "apps/presence/contracts/assets.lock.json",
            "root": "apps/presence/unity/Assets/PresenceAssets",
        }
        self.entries = [self.pin("rock/rock.fbx", b"rock mesh " * 100), self.pin("rock/textures/rock_diff_1k.jpg", b"pixels " * 50)]
        self.write_lock(self.entries)

    def pin(self, rel: str, data: bytes) -> dict:
        path = self.source / rel.replace("/", "_")
        path.write_bytes(data)
        return {"path": rel, "url": path.as_uri(), "bytes": len(data), "md5": hashlib.md5(data).hexdigest()}  # noqa: S324

    def write_lock(self, entries) -> None:
        self.lock_path.write_text(json.dumps({"v": 1, "files": entries}), encoding="utf-8")


class FetchTests(AssetsCase):
    def test_missing_files_are_fetched_and_a_second_run_fetches_nothing(self):
        self.assertEqual(self.call("assets", "--check"), 4)
        self.assertIn("2 file(s) missing", self.output)
        self.assertEqual(self.call("assets"), 0, self.output)
        self.assertEqual((self.root / "rock" / "rock.fbx").read_bytes(), b"rock mesh " * 100)
        self.assertTrue((self.root / "rock" / "textures" / "rock_diff_1k.jpg").is_file())
        self.assertIn("2 fetched", self.step("assets")["detail"])
        self.assertEqual(self.call("assets"), 0)
        self.assertIn("0 fetched", self.step("assets")["detail"])
        self.assertEqual(self.call("assets", "--check"), 0)

    def test_a_file_that_does_not_match_its_pin_is_refused_and_not_left_behind(self):
        (self.source / "rock_rock.fbx").write_bytes(b"something else entirely, under the same name")
        self.assertEqual(self.call("assets"), 1)
        self.assertEqual(self.latest["status"], "failed")
        self.assertIn("does not match its pin", self.latest["first_failure"]["message"])
        self.assertFalse((self.root / "rock" / "rock.fbx").exists())
        self.assertEqual(list(self.root.rglob("*.part")), [], "no half-written file is left")

    def test_a_wrong_size_is_fetched_again_and_verify_catches_a_changed_file_of_the_right_size(self):
        self.assertEqual(self.call("assets"), 0)
        target = self.root / "rock" / "rock.fbx"
        target.write_bytes(b"truncated")
        self.assertEqual(self.call("assets"), 0)
        self.assertEqual(target.read_bytes(), b"rock mesh " * 100)
        target.write_bytes(bytes(reversed(b"rock mesh " * 100)))
        self.assertEqual(self.call("assets", "--check"), 0, "size alone looks fine")
        self.assertEqual(self.call("assets", "--check", "--verify"), 4)
        self.assertEqual(self.call("assets", "--verify"), 0)
        self.assertEqual(target.read_bytes(), b"rock mesh " * 100)

    def test_a_lock_entry_can_never_write_outside_the_asset_folder(self):
        for unsafe in ("../../escape.txt", "/abs/escape.txt", "C:/escape.txt", "rock/../../escape.txt"):
            self.write_lock([dict(self.entries[0], path=unsafe)])
            with self.assertRaises(HarnessError, msg=unsafe):
                assets.read_lock(self.ctx)
        self.write_lock([{"path": "rock/rock.fbx", "url": self.entries[0]["url"]}])
        with self.assertRaises(HarnessError):
            assets.read_lock(self.ctx)

    def test_a_build_fetches_missing_art_before_unity_starts(self):
        self.assertEqual(self.call("build"), 0, self.output)
        steps = [step["name"] for step in self.latest["steps"]]
        self.assertIn("assets", steps)
        self.assertLess(steps.index("assets"), steps.index("build"), "the art is there before the editor runs")
        self.assertIn("2 fetched", self.step("assets")["detail"])
        self.assertTrue((self.root / "rock" / "rock.fbx").is_file())

    def test_a_build_told_not_to_fetch_stops_before_unity_and_names_the_command(self):
        with mock.patch.dict(os.environ, {"NAVIG_UNITY_NO_FETCH": "1"}):
            self.assertEqual(self.call("build"), 4)
        self.assertEqual(self.step("assets")["status"], "blocked")
        self.assertIn("navig unity assets", self.step("assets")["hint"])
        self.assertNotIn("build", [step["name"] for step in self.latest["steps"]], "Unity is not started for a build that cannot be right")
        self.assertFalse((self.root / "rock" / "rock.fbx").exists())

    def test_a_build_whose_art_cannot_be_fetched_fails_before_unity(self):
        (self.source / "rock_rock.fbx").unlink()
        self.assertEqual(self.call("build"), 1)
        self.assertEqual(self.step("assets")["status"], "failed")
        self.assertNotIn("build", [step["name"] for step in self.latest["steps"]])

    def test_a_missing_lock_is_a_reported_failure_not_a_crash(self):
        self.lock_path.unlink()
        self.assertEqual(self.call("build"), 1)
        self.assertIn("navig unity assets --resolve", self.step("assets")["hint"])
        self.assertEqual(self.call("assets"), 1)

    def test_a_project_without_assets_is_untouched(self):
        self.ctx.config.pop("assets")
        self.assertEqual(self.call("assets"), 0)
        self.assertIn("fetches no assets", self.step("assets")["detail"])
        self.assertEqual(self.call("build"), 0, self.output)

    def test_fetched_art_is_not_hashed_as_a_build_input(self):
        self.ctx.config["watch"]["ignore_dirs"] = self.ctx.config["watch"]["ignore_dirs"] + ["PresenceAssets"]
        self.assertEqual(self.call("assets"), 0)
        watched = cli.scan(self.ctx, self.ctx.config["watch"]["apk_inputs"])
        self.assertGreater(len(watched), 0)
        self.assertFalse(any("PresenceAssets" in path for path in watched), "hundreds of megabytes are not re-hashed on every build")
        self.assertFalse(any("PresenceAssets" in problem for problem in cli.meta_problems(self.ctx)), "and need no .meta in git")


class ResolveTests(AssetsCase):
    FILES = {
        "fbx": {"1k": {"fbx": {
            "url": "https://example.invalid/rock.fbx", "size": 10, "md5": "a" * 32,
            "include": {"textures/rock_diff_1k.jpg": {"url": "https://example.invalid/d.jpg", "size": 5, "md5": "b" * 32}},
        }}},
        "Diffuse": {"2k": {"jpg": {"url": "https://example.invalid/g_diff.jpg", "size": 7, "md5": "c" * 32}}},
        "nor_gl": {"2k": {"jpg": {"url": "https://example.invalid/g_nor.jpg", "size": 8, "md5": "d" * 32}}},
    }

    def test_a_model_pins_its_fbx_and_every_texture_it_names(self):
        entries = assets.resolve_one({"asset": "rock", "type": "model", "res": "1k"}, self.FILES)
        self.assertEqual([e["path"] for e in entries], ["rock/rock.fbx", "rock/textures/rock_diff_1k.jpg"])
        self.assertEqual(entries[0], {"path": "rock/rock.fbx", "url": "https://example.invalid/rock.fbx", "bytes": 10, "md5": "a" * 32})

    def test_a_texture_pins_only_the_maps_asked_for(self):
        entries = assets.resolve_one({"asset": "ground", "type": "texture", "res": "2k", "maps": ["diff", "nor_gl"]}, self.FILES)
        self.assertEqual([e["path"] for e in entries], ["ground/ground_diff_2k.jpg", "ground/ground_nor_gl_2k.jpg"])

    def test_what_the_source_does_not_have_is_an_error_that_names_the_asset(self):
        with self.assertRaises(HarnessError) as caught:
            assets.resolve_one({"asset": "rock", "type": "model", "res": "8k"}, self.FILES)
        self.assertIn("rock", str(caught.exception))
        with self.assertRaises(HarnessError):
            assets.resolve_one({"asset": "rock", "type": "sound"}, self.FILES)


class ArchiveTests(AssetsCase):
    """A pinned file may be a zip archive: only the members its entry names are taken out."""

    def archive(self, members: dict) -> bytes:
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as bundle:
            for name, content in members.items():
                bundle.writestr(name, content)
        return data.getvalue()

    def pin_archive(self, members: dict, unpack: list) -> dict:
        entry = self.pin("fire/frames.zip", self.archive(members))
        entry["unpack"] = unpack
        self.write_lock([entry])
        return entry

    def test_named_members_are_taken_out_next_to_the_archive_and_nothing_else(self):
        self.pin_archive({"flame.tga": b"frames", "flame.exr": b"not wanted " * 10}, ["flame.tga"])
        self.assertEqual(self.call("assets"), 0, self.output)
        self.assertEqual((self.root / "fire" / "flame.tga").read_bytes(), b"frames")
        self.assertFalse((self.root / "fire" / "flame.exr").exists())

    def test_a_deleted_member_is_restored_without_downloading_again(self):
        self.pin_archive({"flame.tga": b"frames"}, ["flame.tga"])
        self.assertEqual(self.call("assets"), 0)
        (self.root / "fire" / "flame.tga").unlink()
        (self.source / "fire_frames.zip").unlink()   # the source is gone: only the archive on disk can restore it
        self.assertEqual(self.call("assets"), 0, self.output)
        self.assertEqual((self.root / "fire" / "flame.tga").read_bytes(), b"frames")

    def test_a_member_name_can_never_leave_the_archives_folder(self):
        for unsafe in ("../escape.tga", "sub/flame.tga", "/abs.tga", "C:flame.tga", "..", ""):
            entry = self.pin("fire/frames.zip", self.archive({"flame.tga": b"frames"}))
            entry["unpack"] = [unsafe]
            self.write_lock([entry])
            with self.assertRaises(HarnessError, msg=repr(unsafe)):
                assets.read_lock(self.ctx)

    def test_an_archive_without_the_named_member_is_a_failure(self):
        self.pin_archive({"other.tga": b"frames"}, ["flame.tga"])
        self.assertEqual(self.call("assets"), 1)
        self.assertIn("no member", self.latest["first_failure"]["message"])

    def test_a_file_pinned_as_an_archive_that_is_not_one_is_a_failure(self):
        entry = self.pin("fire/frames.zip", b"this is not a zip file at all")
        entry["unpack"] = ["flame.tga"]
        self.write_lock([entry])
        self.assertEqual(self.call("assets"), 1)
        self.assertIn("not a zip", self.latest["first_failure"]["message"])


class UrlResolveTests(AssetsCase):
    def test_a_file_wanted_by_address_is_measured_and_pinned(self):
        data = b"frames " * 300
        with mock.patch.object(assets, "_get", lambda url, timeout: io.BytesIO(data)):
            entry = assets.resolve_url({
                "asset": "flipbooks", "type": "url", "url": "https://example.org/files/Flame-flipbooks.zip",
                "unpack": ["Flame_16x4.tga"], "license": "CC0",
            })
        self.assertEqual(entry["path"], "flipbooks/Flame-flipbooks.zip")
        self.assertEqual((entry["bytes"], entry["md5"]), (len(data), hashlib.md5(data).hexdigest()))  # noqa: S324
        self.assertEqual((entry["unpack"], entry["license"]), (["Flame_16x4.tga"], "CC0"))

    def test_only_https_addresses_and_safe_member_names_are_pinned(self):
        with self.assertRaises(HarnessError):
            assets.resolve_url({"asset": "x", "type": "url", "url": "http://example.org/a.zip"})
        with mock.patch.object(assets, "_get", lambda url, timeout: io.BytesIO(b"data")):
            with self.assertRaises(HarnessError):
                assets.resolve_url({"asset": "x", "type": "url", "url": "https://example.org/a.zip", "unpack": ["../a.tga"]})

    def test_an_empty_download_is_not_pinned(self):
        with mock.patch.object(assets, "_get", lambda url, timeout: io.BytesIO(b"")):
            with self.assertRaises(HarnessError):
                assets.resolve_url({"asset": "x", "type": "url", "url": "https://example.org/a.zip"})

