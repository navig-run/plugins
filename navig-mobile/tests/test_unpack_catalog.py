"""Screenshots, version catalog, OUTDATED list, gallery — network-free throughout."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_mobile.commands.unpack_pc import unpack_app
from navig_mobile.unpack import catalog, pc

runner = CliRunner()
JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 64


def _root(tmp_path: Path, games: dict) -> Path:
    pc.save_manifest(tmp_path, {"created": "now", "games": games})
    return tmp_path


def _steam_json(url: str, *, params=None, timeout=20):
    if "search/results" in url:
        return {"items": [{"name": "Fake Game", "logo": "https://cdn.steam/apps/4242/capsule.jpg"}]}
    if "appdetails" in url:
        return {"4242": {"success": True, "data": {
            "name": "Fake Game",
            "screenshots": [{"path_full": "https://cdn.steam/ss_full.jpg"}],
            "header_image": "https://cdn.steam/header.jpg"}}}
    return {}


def _wikidata_json(url: str, *, params=None, timeout=20):
    # the action lives in params, not the URL — both calls hit w/api.php
    action = (params or {}).get("action")
    if action == "wbsearchentities":
        return {"search": [{"id": "Q9"}]}
    if action == "wbgetentities":
        return {"entities": {"Q9": {"claims": {"P18": [
            {"mainsnak": {"datavalue": {"value": "Fake_Game_cover.jpg"}}}]}}}}
    return {}


# ── screenshots ──────────────────────────────────────────────────────────────

def test_fetch_screenshot_steam_first(tmp_path):
    rec = catalog.fetch_screenshot(tmp_path, "Fake Game",
                                   get_json=_steam_json, get_bytes=lambda u, **k: JPEG)
    assert rec["source"] == "steam"
    assert rec["appid"] == "4242"
    assert (tmp_path / "screenshot.jpg").read_bytes() == JPEG


def test_fetch_screenshot_wikidata_fallback(tmp_path):
    def no_steam(url, **kw):
        if "steampowered" in url:
            return {"items": []}
        return _wikidata_json(url, **kw)

    rec = catalog.fetch_screenshot(tmp_path, "Obscure Classic",
                                   get_json=no_steam, get_bytes=lambda u, **k: JPEG)
    assert rec["source"] == "wikidata"
    assert "Special:FilePath" in rec["url"]
    assert (tmp_path / "screenshot.jpg").exists()


def test_fetch_screenshot_miss_records_nothing(tmp_path):
    rec = catalog.fetch_screenshot(tmp_path, "Unknown", get_json=lambda *a, **k: {},
                                   get_bytes=lambda *a, **k: b"")
    assert rec["screenshot"] is None
    assert not list(tmp_path.glob("screenshot.*"))


def test_fetch_screenshot_rejects_html_error_page(tmp_path):
    rec = catalog.fetch_screenshot(tmp_path, "Fake Game", get_json=_steam_json,
                                   get_bytes=lambda u, **k: b"<!DOCTYPE html><html>403")
    # steam candidate produced HTML → not an image → chain continues → miss
    assert rec["screenshot"] is None


def test_fetch_screenshot_resume_and_force(tmp_path):
    (tmp_path / "screenshot.png").write_bytes(b"\x89PNG\r\n\x1a\n\0")
    rec = catalog.fetch_screenshot(tmp_path, "Fake Game", get_json=_steam_json,
                                   get_bytes=lambda u, **k: JPEG)
    assert rec["source"] == "existing"
    forced = catalog.fetch_screenshot(tmp_path, "Fake Game", force=True,
                                      get_json=_steam_json, get_bytes=lambda u, **k: JPEG)
    assert forced["source"] == "steam"
    assert (tmp_path / "screenshot.jpg").exists()


# ── version parsing / comparing ──────────────────────────────────────────────

@pytest.mark.parametrize("name,parts,want", [
    ("ATOM RPG v1.112", ["ATOM RPG v1.112.7z"], ("1.112", "semver")),
    ("Power and Revolution ... 2019 v6.46", ["x.001"], ("6.46", "named-year")),
    ("Two Point Hospital 1.17.38340", [], ("1.17.38340", "semver")),
    ("Democracy 3", [], ("unknown", "unknown")),
    ("SimCity 4 1.1.641 hotfix_(25621)", [], ("1.1.641", "semver")),
    ("Realpolitiks_II_1.09_(60591)", [], ("1.09", "semver")),
])
def test_parse_local_version(name, parts, want):
    assert catalog.parse_local_version(name, parts) == want


def test_version_lt_is_honest_about_incomparable():
    assert catalog.version_lt("1.0", "2.0") is True
    assert catalog.version_lt("2.0", "1.0") is False
    assert catalog.version_lt("unknown", "2.0") is None
    assert catalog.version_lt("build 60591", "2.0") is None


# ── catalog + OUTDATED.md ────────────────────────────────────────────────────

def _catalog_root(tmp_path: Path) -> Path:
    games = {
        "Old Game v0.1": {"status": "done", "parts": ["Old Game v0.1.zip"], "size": 1},
        "Fresh Game v9.9": {"status": "done", "parts": ["Fresh Game v9.9.zip"], "size": 1},
        "Broken Game": {"status": "failed", "parts": ["Broken Game.7z"],
                        "size": 1, "error": "SOURCE DAMAGED: re-download"},
        "Mod Installer": {"status": "needs-install", "parts": ["mod.exe"], "size": 1},
        "Copy of Old": {"status": "duplicate", "parts": ["Old (1).zip"], "size": 1,
                        "duplicate_of": "Old Game v0.1"},
        "Skipped Apk": {"status": "skipped", "parts": ["x.apk"], "size": 1},
    }
    root = _root(tmp_path, games)
    research = root / "_catalog" / "research"
    research.mkdir(parents=True, exist_ok=True)
    (research / f"{pc.safe_name('Old Game v0.1')}.json").write_text(json.dumps({
        "name": "Old Game", "latest_version": "2.0",
        "source_url": "https://example.com/patch", "confidence": "high",
        "checked_at": "2026-10-16"}), encoding="utf-8")
    (research / f"{pc.safe_name('Fresh Game v9.9')}.json").write_text(json.dumps({
        "name": "Fresh Game", "latest_version": "9.0",
        "source_url": "https://example.com/fresh", "confidence": "high",
        "checked_at": "2026-10-16"}), encoding="utf-8")
    return root


def test_build_catalog_and_outdated_list(tmp_path):
    root = _catalog_root(tmp_path)
    summary = catalog.build_catalog(root, probe=False, log=lambda _m: None)

    data = json.loads((root / "_catalog" / "catalog.json").read_text(encoding="utf-8"))
    names = set(data["games"])
    assert "Old Game v0.1" in names and "Fresh Game v9.9" in names
    assert "Broken Game" in names
    assert "Mod Installer" not in names  # installers never enter the list
    assert "Copy of Old" not in names and "Skipped Apk" not in names
    assert data["games"]["Old Game v0.1"]["outdated"] is True
    assert data["games"]["Fresh Game v9.9"]["outdated"] is False

    text = (root / "OUTDATED.md").read_text(encoding="utf-8")
    assert "## Re-download (damaged sources)" in text
    assert "Broken Game" in text and "SOURCE DAMAGED" in text
    assert "| Old Game v0.1 |" in text and "https://example.com/patch" in text
    assert "Mod Installer" not in text and "Copy of Old" not in text
    assert summary["outdated"] == 1 and summary["damaged"] == 1


def test_build_catalog_without_research_lists_unknowns(tmp_path):
    root = _root(tmp_path, {"Mystery Title": {"status": "done", "parts": ["mystery.zip"],
                                              "size": 1}})
    catalog.build_catalog(root, probe=False, log=lambda _m: None)
    text = (root / "OUTDATED.md").read_text(encoding="utf-8")
    assert "Needs manual check" in text
    assert "Mystery Title" in text  # unknown versions go to manual check, never to outdated


# ── CLI commands ─────────────────────────────────────────────────────────────

def test_cli_screenshot_resume_flow(tmp_path, monkeypatch):
    root = _catalog_root(tmp_path)
    gd = root / pc.GAMES_DIR / pc.safe_name("Old Game v0.1")
    gd.mkdir(parents=True)
    monkeypatch.setattr(catalog, "_default_get_json", _steam_json)
    monkeypatch.setattr(catalog, "_default_get", lambda u, **k: JPEG)

    res = runner.invoke(unpack_app, ["screenshot", str(root), "--max-workers", "1"],
                        catch_exceptions=False)
    assert res.exit_code == 0, res.output
    assert (gd / "screenshot.jpg").exists()
    assert "screenshot.jpg (steam)" in res.output
    # resume: a second run reports existing, does not refetch
    res2 = runner.invoke(unpack_app, ["screenshot", str(root), "--max-workers", "1"],
                         catch_exceptions=False)
    assert "existing" in res2.output


def test_cli_versions_writes_outdated(tmp_path):
    root = _catalog_root(tmp_path)
    res = runner.invoke(unpack_app, ["versions", str(root)], catch_exceptions=False)
    assert res.exit_code == 0, res.output
    assert (root / "OUTDATED.md").exists()


def test_cli_report_gallery_builds_before_failure_exit(tmp_path):
    root = _catalog_root(tmp_path)
    gd = root / pc.GAMES_DIR / pc.safe_name("Fresh Game v9.9")
    gd.mkdir(parents=True)
    (gd / "screenshot.jpg").write_bytes(JPEG)

    res = runner.invoke(unpack_app, ["report", str(root), "--gallery"],
                        catch_exceptions=False)
    gallery = root / pc.GAMES_DIR / "gallery.html"
    assert gallery.exists(), res.output  # built BEFORE the failed-games Exit(1)
    html = gallery.read_text(encoding="utf-8")
    assert "Fresh Game v9.9" in html
    assert res.exit_code == 1  # Broken Game is failed — honest non-zero
    assert "not extracted" in res.output


def test_cli_relang_refiles(tmp_path):
    root = _root(tmp_path, {"Rus Game": {"status": "done", "parts": ["r.zip"], "size": 1}})
    und = root / pc.GAMES_DIR / "Rus Game" / "extract" / "loc" / "und" / "data"
    und.mkdir(parents=True)
    (und / "strings.txt").write_text("Очень длинная русская строка с кучей букв тут. " * 4,
                                     encoding="utf-8")

    res = runner.invoke(unpack_app, ["relang", str(root)], catch_exceptions=False)
    assert res.exit_code == 0, res.output
    assert "refiled 1" in res.output
    assert (root / pc.GAMES_DIR / "Rus Game" / "extract" / "loc" / "ru" / "data"
            / "strings.txt").exists()


def test_cli_requires_manifest(tmp_path):
    res = runner.invoke(unpack_app, ["versions", str(tmp_path)], catch_exceptions=False)
    assert res.exit_code == 2
    assert "ingest" in res.output


# ── wikidata fallback hardening ──────────────────────────────────────────────

def test_wikidata_scans_every_hit_and_prefers_game_descriptions():
    def fake(url, *, params=None, timeout=20):
        action = (params or {}).get("action")
        if action == "wbsearchentities":
            return {"search": [
                {"id": "Q1", "description": "Russian writer"},
                {"id": "Q2", "description": "video game"}]}
        if action == "wbgetentities":
            ids = (params or {}).get("ids", "").split("|")
            out = {"entities": {}}
            for i in ids:
                claims = {}
                if i == "Q1":
                    claims = {"P18": [{"mainsnak": {"datavalue": {"value": "writer.jpg"}}}]}
                elif i == "Q2":
                    claims = {"P18": [{"mainsnak": {"datavalue": {"value": "game_cover.jpg"}}}]}
                out["entities"][i] = {"claims": claims}
            return out
        return {}

    url = catalog.wikidata_image_url("Gorky", get_json=fake)
    assert url is not None and "game_cover.jpg" in url  # the GAME hit wins over the writer


def test_wikidata_falls_through_hits_without_p18():
    def fake(url, *, params=None, timeout=20):
        action = (params or {}).get("action")
        if action == "wbsearchentities":
            return {"search": [{"id": "Q1", "description": "video game"},
                               {"id": "Q2", "description": "novel"}]}
        if action == "wbgetentities":
            ids = (params or {}).get("ids", "").split("|")
            out = {"entities": {}}
            for i in ids:
                claims = {"P18": [{"mainsnak": {"datavalue": {"value": "novel.jpg"}}}]} \
                    if i == "Q2" else {}
                out["entities"][i] = {"claims": claims}
            return out
        return {}

    url = catalog.wikidata_image_url("Something", get_json=fake)
    assert url is not None and "novel.jpg" in url  # first hit had no image → second used


def test_wikidata_retries_in_russian_when_english_finds_nothing():
    calls = []

    def fake(url, *, params=None, timeout=20):
        action = (params or {}).get("action")
        if action == "wbsearchentities":
            calls.append((params or {}).get("language"))
            if (params or {}).get("language") == "ru":
                return {"search": [{"id": "Q7", "description": "видеоигра"}]}
            return {"search": []}
        if action == "wbgetentities":
            return {"entities": {"Q7": {"claims": {"P18": [
                {"mainsnak": {"datavalue": {"value": "петька.jpg"}}}]}}}}
        return {}

    url = catalog.wikidata_image_url("Петька", get_json=fake)
    assert calls == ["en", "ru"]
    assert url is not None and "%D0%BF" in url  # URL-encoded Cyrillic filename


# ── search variants (messy manifest names) ──────────────────────────────────

@pytest.mark.parametrize("name,want_contains", [
    ("RimWorld.Royalty v1.1.2552", ["RimWorld.Royalty v1.1.2552", "RimWorld Royalty"]),
    ("Two Point Hospital 1.17.38340", ["Two Point Hospital"]),
    ("Hacknet v5.069", ["Hacknet"]),
    ("Realpolitiks_II_1.09_(60591)_gog", ["Realpolitiks II gog", "Realpolitiks II"]),
    ("Gorky", ["Gorky"]),
])
def test_search_variants_strip_version_tails(name, want_contains):
    variants = catalog.search_variants(name)
    for expected in want_contains:
        assert expected in variants, f"{expected!r} not in {variants!r}"


def test_steam_search_tries_variants(monkeypatch):
    seen = []

    def fake(url, *, params=None, timeout=20):
        term = (params or {}).get("term", "")
        seen.append(term)
        if term == "RimWorld Royalty":
            return {"items": [{"name": "RimWorld",
                               "logo": "https://cdn/steam/apps/294100/capsule.jpg"}]}
        return {"items": []}

    hit = catalog.steam_search("RimWorld.Royalty v1.1.2552", get_json=fake)
    assert hit and hit["appid"] == "294100"
    assert "RimWorld Royalty" in seen  # the clean variant was actually queried


def test_cli_report_open_builds_gallery_and_launches_browser(tmp_path, monkeypatch):
    import os as _os

    root = _catalog_root(tmp_path)
    gd = root / pc.GAMES_DIR / pc.safe_name("Fresh Game v9.9")
    gd.mkdir(parents=True)
    (gd / "screenshot.jpg").write_bytes(JPEG)

    opened = []
    monkeypatch.setattr(_os, "startfile", lambda p: opened.append(p))  # type: ignore[attr-defined]

    res = runner.invoke(unpack_app, ["report", str(root), "--open"],
                        catch_exceptions=False)
    assert (root / pc.GAMES_DIR / "gallery.html").exists()
    assert opened and opened[0].endswith("gallery.html")
    assert res.exit_code == 1  # failed game still reported honestly


def test_cli_report_explorer_flag_builds_gallery(tmp_path, monkeypatch):
    import navig_mobile.commands.unpack_pc as mod

    root = _catalog_root(tmp_path)
    gd = root / pc.GAMES_DIR / pc.safe_name("Fresh Game v9.9")
    gd.mkdir(parents=True)
    (gd / "screenshot.jpg").write_bytes(JPEG)

    seen = []
    monkeypatch.setattr(mod, "_open_explorer", lambda folder: seen.append(folder))

    res = runner.invoke(unpack_app, ["report", str(root), "--explorer"],
                        catch_exceptions=False)
    assert (root / pc.GAMES_DIR / "gallery.html").exists()
    assert seen and str(seen[0]).endswith("_games")
    assert res.exit_code == 1
