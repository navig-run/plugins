"""The user-deployable mailroom Worker: template rendering and the wrangler argv.

Nothing here touches Cloudflare. The argv *is* the contract — a wrong match value routes a
stranger's domain, and a catch-all with a worker action is the one command wrangler refuses.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from navig_email import mailroom_edge as M


def _values(**over: str) -> M.TemplateVars:
    base = {
        "worker_name": "navig-mailroom",
        "domain": "example.com",
        "forward_to": "inbox@example.com",
        "default_from": "mailroom@example.com",
        "default_from_name": "Example mailroom",
        "notify_aliases": "support,hello",
    }
    base.update(over)
    return M.TemplateVars(**base)


def test_render_fills_known_placeholders_and_leaves_unknown_ones() -> None:
    out = M.render("name __WORKER_NAME__ and __NOT_OURS__", {"WORKER_NAME": "navig-mailroom"})

    assert out == "name navig-mailroom and __NOT_OURS__"


def test_scaffold_writes_a_deployable_project(tmp_path: Path) -> None:
    written = M.scaffold(tmp_path, _values())

    assert "wrangler.jsonc" in written
    assert "src/index.js" in written
    assert not (tmp_path / "node_modules").exists()

    config = (tmp_path / "wrangler.jsonc").read_text(encoding="utf-8")
    handler = (tmp_path / "src" / "index.js").read_text(encoding="utf-8")

    assert "navig-mailroom" in config
    assert "inbox@example.com" in config
    assert "FORWARD_TO" in handler

    # every placeholder this module owns is filled; an unknown one is left for the operator
    for name in _values().as_dict():
        assert f"__{name}__" not in config
        assert f"__{name}__" not in handler


def test_scaffold_refuses_a_non_empty_directory(tmp_path: Path) -> None:
    (tmp_path / "keep.txt").write_text("somebody else's work", encoding="utf-8")

    with pytest.raises(M.MailroomEdgeError, match="not empty"):
        M.scaffold(tmp_path, _values())

    assert "src/index.js" in M.scaffold(tmp_path, _values(), force=True)


def test_catch_all_forwards_to_a_verified_mailbox() -> None:
    argv = M.catch_all_argv("example.com", destination="inbox@example.com")

    assert argv[-4:] == ["--action-type", "forward", "--action-value", "inbox@example.com"]
    assert "catch-all" in argv


def test_catch_all_drop_needs_no_destination() -> None:
    argv = M.catch_all_argv("example.com", action="drop")

    assert "--action-value" not in argv
    assert argv[-2:] == ["--action-type", "drop"]


def test_catch_all_refuses_a_worker_because_cloudflare_does() -> None:
    with pytest.raises(M.MailroomEdgeError, match="forward or drop"):
        M.catch_all_argv("example.com", action="worker")


def test_a_forward_catch_all_requires_a_destination() -> None:
    with pytest.raises(M.MailroomEdgeError, match="verified destination"):
        M.catch_all_argv("example.com")


def test_rule_routes_one_address_to_the_worker() -> None:
    argv = M.rule_argv("example.com", "codes@example.com", worker="navig-mailroom")

    assert argv[-4:] == ["--action-type", "worker", "--action-value", "navig-mailroom"]
    assert argv[argv.index("--match-value") + 1] == "codes@example.com"
    assert argv[argv.index("--match-field") + 1] == "to"


def test_rule_routes_one_address_to_a_mailbox() -> None:
    argv = M.rule_argv("example.com", "codes@example.com", destination="inbox@example.com")

    assert argv[-4:] == ["--action-type", "forward", "--action-value", "inbox@example.com"]


def test_rule_needs_exactly_one_target() -> None:
    with pytest.raises(M.MailroomEdgeError, match="exactly one"):
        M.rule_argv("example.com", "codes@example.com")
    with pytest.raises(M.MailroomEdgeError, match="exactly one"):
        M.rule_argv("example.com", "codes@example.com", worker="w", destination="inbox@example.com")


def test_health_rows_name_a_missing_namespace() -> None:
    rows = M.health_rows({"worker": "NAVIG mailroom", "domain": "example.com", "forwarding": True})

    assert ("records", "no (no EVENTS namespace)") in rows
    assert ("forwarding", "yes") in rows
