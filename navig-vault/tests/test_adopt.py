"""`vault adopt`: vault first, files second, byte-exact rewrites, safe to re-run."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from navig_vault import keyslots
from navig_vault.adopt import ADOPT, CONFLICT, REUSE, AdoptError, apply_adoption, plan_adoption
from navig_vault.core import Vault
from navig_vault.scan import ScopeError, discover
from navig_vault.session import SessionStore

OPENAI = "sk-proj-" + "Q" * 40
DBPW = "correct-horse-battery"

ENV = (
    "# app config\r\n"
    "OPENAI_API_KEY=" + OPENAI + "\r\n"
    "export DATABASE_PASSWORD='" + DBPW + "'   # keep me\r\n"
    "PORT=3000\r\n"
    "NODE_ENV=development\r\n"
)


@pytest.fixture
def vault(tmp_path):
    keyslots.forget_cached_vmks()
    SessionStore.clear()
    v = Vault(tmp_path / "vault")
    yield v
    v._store.close()
    keyslots.forget_cached_vmks()
    SessionStore.clear()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".env").write_bytes(("﻿" + ENV).encode("utf-8"))
    return root


def _value(v: Vault, label: str) -> str:
    return json.loads(v.get_bytes(label))["value"]


def test_dry_run_plans_and_writes_nothing(vault, project):
    before = (project / ".env").read_bytes()
    plan = plan_adoption(project, vault, project="demo")
    acts = {c.key: (c.action, c.label) for c in plan.selected()}
    assert acts == {
        "OPENAI_API_KEY": (ADOPT, "projects/demo/openai_api_key"),
        "DATABASE_PASSWORD": (ADOPT, "projects/demo/database_password"),
    }
    assert {o["key"] for o in plan.files[0].ordinary} == {"PORT", "NODE_ENV"}
    assert (project / ".env").read_bytes() == before
    assert vault._store.count() == 0
    dumped = json.dumps(plan.as_dict())
    assert OPENAI not in dumped and DBPW not in dumped, "the plan must not carry a value"


def test_apply_stores_then_rewrites_byte_exactly(vault, project):
    apply_adoption(plan_adoption(project, vault, project="demo"), vault)
    assert _value(vault, "projects/demo/openai_api_key") == OPENAI
    assert _value(vault, "projects/demo/database_password") == DBPW
    meta = vault._store.get("projects/demo/openai_api_key").metadata
    assert meta["source"] == "adopt" and meta["env_key"] == "OPENAI_API_KEY"
    expected = ENV.replace(OPENAI, "vault://projects/demo/openai_api_key").replace(
        "'" + DBPW + "'", "vault://projects/demo/database_password")
    assert (project / ".env").read_bytes() == ("﻿" + expected).encode("utf-8")
    assert sorted(p.name for p in project.iterdir()) == [".env"], "no backup or temp file left behind"


def test_rerun_is_a_no_op(vault, project):
    apply_adoption(plan_adoption(project, vault, project="demo"), vault)
    after = (project / ".env").read_bytes()
    again = plan_adoption(project, vault, project="demo")
    assert again.selected() == []
    apply_adoption(again, vault)
    assert (project / ".env").read_bytes() == after


def test_a_crash_after_the_vault_write_finishes_on_the_next_run(vault, project):
    plan = plan_adoption(project, vault, project="demo")
    for c in plan.selected():  # what apply_adoption had stored when the process died
        vault.put(c.label, json.dumps({"value": c.value}).encode(), expected_version=0)
    again = plan_adoption(project, vault, project="demo")
    assert {c.action for c in again.selected()} == {REUSE}
    apply_adoption(again, vault)
    assert "vault://projects/demo/openai_api_key" in (project / ".env").read_text(encoding="utf-8")


def test_a_different_stored_value_is_a_conflict_and_not_touched(vault, project):
    vault.put("projects/demo/openai_api_key", json.dumps({"value": "someone-else"}).encode())
    plan = plan_adoption(project, vault, project="demo")
    conflict = next(c for f in plan.files for c in f.candidates if c.key == "OPENAI_API_KEY")
    assert conflict.action == CONFLICT
    apply_adoption(plan, vault)
    text = (project / ".env").read_text(encoding="utf-8")
    assert OPENAI in text, "a conflicting key keeps its value"
    assert "vault://projects/demo/database_password" in text
    assert _value(vault, "projects/demo/openai_api_key") == "someone-else"


def test_a_label_override_resolves_a_conflict(vault, project):
    vault.put("projects/demo/openai_api_key", json.dumps({"value": "someone-else"}).encode())
    plan = plan_adoption(project, vault, project="demo",
                         labels={"OPENAI_API_KEY": "vault://openai/api_key"})
    assert next(c for c in plan.selected() if c.key == "OPENAI_API_KEY").label == "openai/api_key"


def test_a_vault_failure_rewrites_no_file(vault, project, monkeypatch):
    before = (project / ".env").read_bytes()
    plan = plan_adoption(project, vault, project="demo")
    calls = {"n": 0}
    real = vault.put

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return real(*a, **k)

    monkeypatch.setattr(vault, "put", flaky)
    with pytest.raises(RuntimeError):
        apply_adoption(plan, vault)
    assert (project / ".env").read_bytes() == before


def test_a_file_edited_after_planning_is_not_touched(vault, project):
    plan = plan_adoption(project, vault, project="demo")
    (project / ".env").write_text("EDITED=1\n", encoding="utf-8")
    apply_adoption(plan, vault)
    assert (project / ".env").read_text(encoding="utf-8") == "EDITED=1\n"
    assert plan.files[0].result.startswith("changed")


def test_identical_values_share_one_label(vault, tmp_path):
    root = tmp_path / "p"
    (root / "api").mkdir(parents=True)
    (root / ".env").write_text(f"API_TOKEN={DBPW}\n", encoding="utf-8")
    (root / "api" / ".env.production").write_text(f"SERVICE_TOKEN={DBPW}\n", encoding="utf-8")
    plan = plan_adoption(root, vault, project="p", recursive=True)
    assert len({c.label for c in plan.selected()}) == 1


def test_labels_carry_the_directory_and_environment(vault, tmp_path):
    root = tmp_path / "p"
    (root / "api").mkdir(parents=True)
    (root / "api" / ".env.production").write_text(f"SERVICE_TOKEN={DBPW}\n", encoding="utf-8")
    plan = plan_adoption(root, vault, project="p", recursive=True)
    assert plan.selected()[0].label == "projects/p/api/production/service_token"


def test_only_limits_the_plan(vault, project):
    plan = plan_adoption(project, vault, project="demo", only=("DATABASE_PASSWORD",))
    assert [c.key for c in plan.selected()] == ["DATABASE_PASSWORD"]


def test_an_unparseable_file_is_reported_and_left_alone(vault, tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    (root / ".env").write_text("API_TOKEN='unterminated\n", encoding="utf-8")
    plan = plan_adoption(root, vault)
    assert plan.files[0].error and plan.selected() == []


@pytest.mark.skipif(os.name == "nt", reason="file mode bits are POSIX")
def test_the_rewrite_keeps_the_file_mode(vault, project):
    os.chmod(project / ".env", 0o640)
    apply_adoption(plan_adoption(project, vault, project="demo"), vault)
    assert (project / ".env").stat().st_mode & 0o777 == 0o640


# ── scope ───────────────────────────────────────────────────────────────────


def test_broad_roots_are_refused(tmp_path):
    with pytest.raises(ScopeError):
        discover(Path.home())
    with pytest.raises(ScopeError):
        discover(Path(Path.home().anchor))


def test_excluded_and_linked_directories_are_not_entered(tmp_path):
    root = tmp_path / "p"
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / ".env").write_text("A=1\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / ".env").write_text("A=1\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".env").write_text("A=1\n", encoding="utf-8")
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
        linked = True
    except OSError:  # no symlink privilege on this Windows account
        linked = False
    scope = discover(root, recursive=True, excludes=("src",))
    assert scope.env_files == []
    if linked:
        assert any(s["reason"] == "link not followed" for s in scope.skipped)


def test_a_link_as_the_root_is_refused(tmp_path):
    target = tmp_path / "real.env"
    target.write_text("A=1\n", encoding="utf-8")
    link = tmp_path / "link.env"
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("no symlink privilege")
    with pytest.raises(ScopeError):
        discover(link)


def test_apply_refuses_a_rewrite_that_would_not_parse_the_same(vault, project, monkeypatch):
    import navig_vault.adopt as adopt_mod

    plan = plan_adoption(project, vault, project="demo")
    monkeypatch.setattr(adopt_mod, "_render", lambda fp, cands: fp.env.text + "BROKEN='\n")
    before = (project / ".env").read_bytes()
    with pytest.raises(AdoptError):
        apply_adoption(plan, vault)
    assert (project / ".env").read_bytes() == before
