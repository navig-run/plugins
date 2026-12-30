"""``navig text channel pull`` — the master's episodes rebuilt from what the code renders.

The regression it exists for: ``episodes.py`` rewrote its own lines at import time
(``ru_rewrite.apply(EPISODES)``), so the runtime text matched no literal in the source,
``sync --check`` reported ``occurrences=0`` problems and the copy gate refused every
scheduled run for two weeks. After ``pull --apply`` the same gate is clean.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_text.channel.parse import MasterError, parse_master
from navig_text.channel.pull import pull_master, render_episodes
from navig_text.cli import app as standalone_app

runner = CliRunner()

MASTER = """# ALL TEXTS — demo channel (rev 6)

_Revision 6 = the first one._

## 1 · EPISODES (kinetic videos) — spoken lines, EN / RU / FR

### demo — TX 001 · end card: en “Go.” / ru “Иди.”

**demo-beat-01** (plate `p1`, pause 0.25s)

- [en] A clean line with *one red word*.
- [ru] Чистая строка с *одним красным*.

**demo-beat-02** (plate `—`, pause 1s)

- [en] Second line.
- [ru] Вторая строка.

## 2 · TRANSMISSIONS

### transmission-001 — visual: {"plate": "x"}

- [en][head] Head is here
- [ru][head] Заголовок здесь

## 3 · LORE TEXT POSTS (Telegram EN / VK RU)

**lore-alpha**

- [en] Alpha lore.
- [ru] Лор альфа.

## 4 · POSTS

**post-one**

- [en][title] A title

## 5 · TRANSMISSION post lines (VK/Telegram)

- [tx-001][en] A tx line
"""

EPISODES_PY = '''EPISODES = {
    "demo": {
        "tx": "001",
        "end": {"en": "Go.", "ru": "Иди."},
        "beats": [
            {"plate": "p1", "pause": 0.25, "say": {"en": "A clean line with *one red word*.", "ru": "Чистая строка с *одним красным*."}},
            {"pause": 1, "say": {"en": "Second line.", "ru": "Вторая строка."}},
        ],
    },
}
'''

# The exact shape that broke the channel: a pass that rewrites lines at import time.
REWRITE_TAIL = '''
REWRITES = {"Вторая строка.": "Вторая строка, переписанная по-русски."}
for _ep in EPISODES.values():
    for _b in _ep["beats"]:
        _ru = _b["say"].get("ru")
        if _ru in REWRITES:
            _b["say"]["ru"] = REWRITES[_ru]
'''


def _ws(tmp_path: Path, episodes: str = EPISODES_PY, with_config: bool = True) -> Path:
    (tmp_path / "out").mkdir(exist_ok=True)
    (tmp_path / "out" / "ALL-TEXTS-rev6.md").write_text(MASTER, encoding="utf-8", newline="\n")
    (tmp_path / "episodes.py").write_text(episodes, encoding="utf-8", newline="\n")
    (tmp_path / "transmission.py").write_text("PAGES = {}\n", encoding="utf-8")
    # written in the shape sync itself serialises, so an unchanged lore list is "same"
    from navig_text.channel.sync import pyrepr

    lore = {"id": "alpha", "en": "Alpha lore.", "ru": "Лор альфа."}
    (tmp_path / "lore_texts.py").write_text(
        "LORE = [\n    " + pyrepr(lore, 1) + "\n]\n", encoding="utf-8", newline="\n"
    )
    (tmp_path / "publish_kit.py").write_text(
        'POSTS = {"one": {"title": {"en": "A title"}}}\n'
        'TX_POSTS = {"001": {"en": "A tx line"}}\n',
        encoding="utf-8",
    )
    (tmp_path / "story_kit.py").write_text("STORIES = []\n", encoding="utf-8")
    if with_config:
        (tmp_path / "channel.json").write_text(
            json.dumps({"master": "out/ALL-TEXTS-rev6.md", "sweep": {"allow": []}}, indent=2) + "\n",
            encoding="utf-8",
        )
    return tmp_path


def _master(ws: Path) -> Path:
    return ws / "out" / "ALL-TEXTS-rev6.md"


# ── in sync: nothing to do ─────────────────────────────────────────────────────
def test_in_sync_master_reports_nothing(tmp_path: Path):
    ws = _ws(tmp_path)
    res = pull_master(ws, _master(ws), apply=True)
    assert res.in_sync and not res.applied
    assert not (ws / "out" / "ALL-TEXTS-rev7.md").exists()


def test_render_matches_the_handwritten_section(tmp_path: Path):
    """The renderer reproduces the master format byte for byte when nothing changed."""
    ws = _ws(tmp_path)
    from navig_text.workspace import load_workspace_module

    EP = load_workspace_module(ws, "episodes")
    lines = MASTER.split("\n")
    s, e = lines.index(next(x for x in lines if x.startswith("## 1 ·"))), lines.index(
        next(x for x in lines if x.startswith("## 2 ·"))
    )
    assert render_episodes(EP.EPISODES) == lines[s + 1:e]


# ── the regression: an import-time rewrite ─────────────────────────────────────
def test_import_time_rewrite_blocks_sync_until_pull(tmp_path: Path):
    ws = _ws(tmp_path, episodes=EPISODES_PY + REWRITE_TAIL)
    before = runner.invoke(standalone_app, ["channel", "sync", "--check", "-C", str(ws)])
    assert before.exit_code == 1, before.output  # occurrences=0 problem: the old outage

    res = pull_master(ws, _master(ws), apply=True)
    assert res.changed == ["demo"] and res.applied and res.config_updated

    after = runner.invoke(standalone_app, ["channel", "sync", "--check", "-C", str(ws)])
    assert after.exit_code == 0, after.output
    lint = runner.invoke(standalone_app, ["channel", "lint", "-C", str(ws)])
    assert lint.exit_code == 0, lint.output


def test_apply_writes_next_revision_and_keeps_the_old(tmp_path: Path):
    ws = _ws(tmp_path, episodes=EPISODES_PY + REWRITE_TAIL)
    old_bytes = _master(ws).read_bytes()
    pull_master(ws, _master(ws), apply=True)

    assert _master(ws).read_bytes() == old_bytes  # history is never overwritten
    new = ws / "out" / "ALL-TEXTS-rev7.md"
    text = new.read_text(encoding="utf-8")
    assert text.startswith("# ALL TEXTS — demo channel (rev 7)")
    assert "_Revision 7 (" in text and "changed: demo" in text
    assert "Вторая строка, переписанная по-русски." in text
    assert json.loads((ws / "channel.json").read_text(encoding="utf-8"))["master"] == (
        "out/ALL-TEXTS-rev7.md"
    )
    # every other section is untouched
    old_p, new_p = parse_master(_master(ws)), parse_master(new)
    for key in ("tx", "lore", "posts", "txlines"):
        assert old_p[key] == new_p[key]


def test_dry_run_writes_nothing(tmp_path: Path):
    ws = _ws(tmp_path, episodes=EPISODES_PY + REWRITE_TAIL)
    cfg = (ws / "channel.json").read_bytes()
    res = pull_master(ws, _master(ws), apply=False)
    assert res.changed == ["demo"] and not res.applied
    assert not (ws / "out" / "ALL-TEXTS-rev7.md").exists()
    assert (ws / "channel.json").read_bytes() == cfg


def test_new_episode_is_added(tmp_path: Path):
    extra = EPISODES_PY + '''
EPISODES["fresh"] = {"tx": "YT 01", "end": {"en": "Now."},
                     "beats": [{"plate": "q", "pause": 0.5, "say": {"en": "New one.", "sayv": {"en": "x"}}}]}
'''
    ws = _ws(tmp_path, episodes=extra)
    res = pull_master(ws, _master(ws), apply=True)
    assert res.added == ["fresh"]
    text = (ws / "out" / "ALL-TEXTS-rev7.md").read_text(encoding="utf-8")
    assert "### fresh — TX YT 01 · end card: en “Now.”" in text
    assert "[sayv]" not in text  # a non-language key never becomes a master line


def test_refuses_to_overwrite_an_existing_revision(tmp_path: Path):
    ws = _ws(tmp_path, episodes=EPISODES_PY + REWRITE_TAIL)
    (ws / "out" / "ALL-TEXTS-rev7.md").write_text("someone's draft\n", encoding="utf-8")
    with pytest.raises(MasterError, match="already exists"):
        pull_master(ws, _master(ws), apply=True)
    assert (ws / "out" / "ALL-TEXTS-rev7.md").read_text(encoding="utf-8") == "someone's draft\n"


def test_refuses_a_line_break_in_a_spoken_line(tmp_path: Path):
    broken = EPISODES_PY.replace('"Second line."', '"Second\\nline."')
    ws = _ws(tmp_path, episodes=broken)
    with pytest.raises(MasterError, match="line break"):
        pull_master(ws, _master(ws), apply=True)


def test_without_channel_json_only_the_file_is_written(tmp_path: Path):
    ws = _ws(tmp_path, episodes=EPISODES_PY + REWRITE_TAIL, with_config=False)
    res = pull_master(ws, _master(ws), apply=True)
    assert res.applied and not res.config_updated
    assert (ws / "out" / "ALL-TEXTS-rev7.md").is_file()


# ── generated episodes (built at import time from that day's data) ────────────
GENERATED_TAIL = '''
def _report():
    return {"tx": "REPORT", "end": {"en": "Today."},
            "beats": [{"plate": "n", "pause": 0.5, "say": {"en": "Built this morning."}}]}

EPISODES["news"] = _report()
'''


def _declare_generated(ws: Path) -> None:
    cfg = json.loads((ws / "channel.json").read_text(encoding="utf-8"))
    cfg["generated"] = {"episodes": ["news"]}
    (ws / "channel.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def test_declared_generated_episode_never_enters_the_master(tmp_path: Path):
    ws = _ws(tmp_path, episodes=EPISODES_PY + REWRITE_TAIL + GENERATED_TAIL)
    _declare_generated(ws)
    res = pull_master(ws, _master(ws), apply=True)
    assert "news" not in res.added
    assert "### news" not in (ws / "out" / "ALL-TEXTS-rev7.md").read_text(encoding="utf-8")
    for verb in (["channel", "sync", "--check"], ["channel", "lint"]):
        r = runner.invoke(standalone_app, [*verb, "-C", str(ws)])
        assert r.exit_code == 0, (verb, r.output)


def test_undeclared_generated_episode_still_fails_loudly(tmp_path: Path):
    """Explicit on purpose: a block that is simply missing must stay a problem."""
    ws = _ws(tmp_path, episodes=EPISODES_PY + GENERATED_TAIL)
    r = runner.invoke(standalone_app, ["channel", "lint", "-C", str(ws)])
    assert r.exit_code == 1 and "news" in r.output, r.output


def test_generated_episode_left_in_the_master_is_a_sync_problem(tmp_path: Path):
    ws = _ws(tmp_path, episodes=EPISODES_PY + REWRITE_TAIL + GENERATED_TAIL)
    pull_master(ws, _master(ws), apply=True)  # undeclared: news lands in rev7
    _declare_generated(ws)                    # ...then gets declared
    r = runner.invoke(standalone_app, ["channel", "sync", "--check", "-C", str(ws)])
    assert r.exit_code == 1 and "generated at import time" in r.output, r.output


# ── CLI ───────────────────────────────────────────────────────────────────────
def test_cli_check_exit_codes(tmp_path: Path):
    ws = _ws(tmp_path)
    ok = runner.invoke(standalone_app, ["channel", "pull", "--check", "-C", str(ws)])
    assert ok.exit_code == 0, ok.output

    (tmp_path / "lag").mkdir()
    ws2 = _ws(tmp_path / "lag", episodes=EPISODES_PY + REWRITE_TAIL)
    lag = runner.invoke(standalone_app, ["channel", "pull", "--check", "-C", str(ws2)])
    assert lag.exit_code == 1, lag.output
    assert not (ws2 / "out" / "ALL-TEXTS-rev7.md").exists()


def test_cli_apply_and_check_are_exclusive(tmp_path: Path):
    ws = _ws(tmp_path)
    r = runner.invoke(standalone_app, ["channel", "pull", "--apply", "--check", "-C", str(ws)])
    assert r.exit_code == 2


def test_cli_json(tmp_path: Path):
    ws = _ws(tmp_path, episodes=EPISODES_PY + REWRITE_TAIL)
    r = runner.invoke(standalone_app, ["channel", "pull", "--json", "-C", str(ws)])
    assert r.exit_code == 0, r.output
    data = json.loads(r.output)
    assert data["changed"] == ["demo"] and data["applied"] is False
