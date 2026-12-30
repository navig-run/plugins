"""Pull the episodes the code renders back into a NEW master revision.

``sync`` only goes master → scripts. When the scripts move first — a rewrite pass
applied at import time (``episodes.py`` runs ``ru_rewrite`` / ``lang_rewrite`` over
``EPISODES``), new episodes merged in from another module, or hand edits — the master
falls behind, every changed line becomes a literal ``sync`` cannot find
(``occurrences=0``), and the copy gate refuses every scheduled run until someone
rebuilds the master by hand. That happened twice (2026-12-02, 2026-12-08); the second
time the channel stayed blocked for two weeks.

``pull`` is the reverse direction, for exactly one section: ``## 1 · EPISODES`` is
re-rendered from the RUNTIME ``EPISODES`` (what a render actually speaks), into the next
revision file — ``ALL-TEXTS-rev{N+1}.md`` — never over the current one. Every other
section is copied byte for byte. Before anything is written the new text is parsed
back and compared with the runtime values; one disagreement refuses the write.

``channel.json`` ``"master"`` is pointed at the new revision when the workspace
declares one, so ``sync --check`` / ``lint`` read it on the next run. Episodes the
workspace declares as generated (``"generated": {"episodes": [...]}``) are built at
import time from that day's data and never enter the master.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from navig_text.channel.parse import MasterError, parse_master
from navig_text.workspace import generated_episodes, load_workspace_module

__all__ = ["PullResult", "pull_master", "render_episodes"]

#: The languages a master line can carry (the parser reads exactly these).
LANGS = ("en", "ru", "fr")

_SECTION_1 = re.compile(r"^## 1 ·")
_ANY_SECTION = re.compile(r"^## ")
_TITLE = re.compile(r"^(# .*?\(rev )(\d+)(\).*)$")
_REV_IN_NAME = re.compile(r"-rev(\d+)$")


@dataclass
class PullResult:
    master: Path
    target: Optional[Path] = None
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    lines_changed: int = 0
    applied: bool = False
    config_updated: bool = False

    @property
    def in_sync(self) -> bool:
        return not (self.added or self.removed or self.changed)

    def render(self) -> str:
        if self.in_sync:
            return f"  {self.master.name}: §1 already matches the episodes the code renders"
        out = [f"  {self.master.name} → {self.target.name if self.target else '?'}"]
        for label, names in (("added", self.added), ("changed", self.changed),
                             ("removed", self.removed)):
            if names:
                out.append(f"  {label} ({len(names)}): {', '.join(names)}")
        out.append(f"  {self.lines_changed} line(s) differ in §1")
        out.append("  APPLIED" if self.applied else "  (dry — run with --apply to write)")
        if self.config_updated:
            out.append("  channel.json master → " + (self.target.name if self.target else "?"))
        return "\n".join(out)


def _fmt_pause(p) -> str:
    return f"{float(p):g}" if isinstance(p, (int, float)) else str(p)


def _check_value(where: str, value: str) -> None:
    if "\n" in value or "\r" in value:
        raise MasterError(
            f"{where}: a line break inside a spoken line cannot live in the master"
            " (one line per language) — split the beat in the script first"
        )


def render_episodes(episodes: dict) -> list[str]:
    """The body of ``## 1 · EPISODES`` (everything after its header line).

    Format (the one ``parse_master`` reads)::

        ### <name> — TX <tx> · end card: en “…” / ru “…”

        **<name>-beat-01** (plate `<plate|—>`, pause <p>s)

        - [en] …
        - [ru] …
    """
    out: list[str] = [""]
    for name, data in episodes.items():
        end = data.get("end") or {}
        for lang, val in end.items():
            _check_value(f"{name}.end.{lang}", str(val))
        ends = " / ".join(f"{lang} “{val}”" for lang, val in end.items() if lang in LANGS)
        out += [f"### {name} — TX {data.get('tx', '')} · end card: {ends}", ""]
        for i, beat in enumerate(data.get("beats") or [], 1):
            plate = beat.get("plate") or "—"
            pause = beat.get("pause")
            ptxt = f", pause {_fmt_pause(pause)}s" if pause is not None else ""
            out += [f"**{name}-beat-{i:02d}** (plate `{plate}`{ptxt})", ""]
            for lang, val in (beat.get("say") or {}).items():
                if lang not in LANGS:  # e.g. a per-voice variant map — not a master line
                    continue
                _check_value(f"{name}[{i - 1}].{lang}", str(val))
                out.append(f"- [{lang}] {val}")
            out.append("")
    return out


def _section_1(lines: list[str]) -> tuple[int, int]:
    """(header index, index of the next section header) for ``## 1 ·``."""
    start = next((i for i, ln in enumerate(lines) if _SECTION_1.match(ln)), None)
    if start is None:
        raise MasterError("master has no '## 1 ·' section")
    end = next(
        (i for i in range(start + 1, len(lines)) if _ANY_SECTION.match(lines[i])),
        len(lines),
    )
    return start, end


def _revision(path: Path, title: Optional[str]) -> int:
    m = _REV_IN_NAME.search(path.stem)
    if m:
        return int(m.group(1))
    if title:
        t = _TITLE.match(title)
        if t:
            return int(t.group(2))
    raise MasterError(
        f"cannot tell the revision of {path.name} — name it ALL-TEXTS-rev<N>.md"
    )


def _spoken(episodes: dict) -> dict:
    """The values a master can hold, keyed like the parsed master: name → {end, beats}."""
    out = {}
    for name, data in episodes.items():
        out[name] = {
            "end": {k: str(v) for k, v in (data.get("end") or {}).items() if k in LANGS},
            "beats": [
                {k: str(v) for k, v in (b.get("say") or {}).items() if k in LANGS}
                for b in data.get("beats") or []
            ],
        }
    return out


def _from_parsed(parsed) -> dict:
    return {
        name: {"end": dict(ep["end"]), "beats": [dict(b["lines"]) for b in ep["beats"]]}
        for name, ep in parsed.episodes.items()
    }


def _parse_text(text: str):
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "master.md"
        p.write_text(text, encoding="utf-8")
        return parse_master(p)


def pull_master(ws: Path, master: Path, *, apply: bool = False,
                today: Optional[_dt.date] = None) -> PullResult:
    """Compare §1 with the runtime episodes; with ``apply``, write rev N+1."""
    master = Path(master)
    text = master.read_text(encoding="utf-8").replace("\r", "")
    lines = text.split("\n")
    start, end = _section_1(lines)

    EP = load_workspace_module(ws, "episodes")
    generated = generated_episodes(ws)
    episodes = {n: d for n, d in EP.EPISODES.items() if n not in generated}
    runtime = _spoken(episodes)
    current = _from_parsed(parse_master(master))

    res = PullResult(master=master)
    res.added = [n for n in runtime if n not in current]
    res.removed = [n for n in current if n not in runtime]
    res.changed = [n for n in runtime if n in current and runtime[n] != current[n]]
    if res.in_sync:
        return res

    body = render_episodes(episodes)
    old_body = lines[start + 1:end]
    # a section ends on the blank line before the next header — keep that shape
    if old_body and old_body[-1] == "" and body and body[-1] != "":
        body.append("")
    res.lines_changed = sum(1 for a, b in zip(old_body, body) if a != b) + abs(
        len(old_body) - len(body)
    )

    rev = _revision(master, lines[0] if lines else None)
    target = master.with_name(f"ALL-TEXTS-rev{rev + 1}.md")
    res.target = target

    new_lines = lines[:start + 1] + body + lines[end:]
    day = (today or _dt.date.today()).isoformat()
    summary = "; ".join(
        f"{label}: {', '.join(names)}"
        for label, names in (("added", res.added), ("changed", res.changed),
                             ("removed", res.removed))
        if names
    )
    note = (
        f"_Revision {rev + 1} ({day}) = rev {rev} + §1 re-rendered from the episodes the"
        f" code renders (`navig text channel pull`) — {summary}._"
    )
    t = _TITLE.match(new_lines[0]) if new_lines else None
    if t:
        new_lines[0] = f"{t.group(1)}{rev + 1}{t.group(3)}"
        new_lines[1:1] = ["", note]
    else:
        new_lines[0:0] = [note, ""]
    new_text = "\n".join(new_lines)

    # Round trip: the new master must parse back to exactly what the code speaks,
    # and every other section must be untouched.
    back = _from_parsed(_parse_text(new_text))
    bad = [n for n in runtime if back.get(n) != runtime[n]]
    if bad or set(back) != set(runtime):
        raise MasterError(
            "pull would write a master that does not parse back to the runtime"
            f" episodes ({', '.join(bad) or 'episode set differs'}) — nothing written"
        )
    old_parsed, new_parsed = _parse_text(text), _parse_text(new_text)
    for key in ("tx", "lore", "posts", "txlines", "cards"):
        if old_parsed.get(key) != new_parsed.get(key):
            raise MasterError(f"pull changed section {key!r} — nothing written")

    if not apply:
        return res
    if target.exists():
        raise MasterError(f"{target.name} already exists — refusing to overwrite it")
    target.write_text(new_text, encoding="utf-8", newline="\n")
    res.applied = True

    cfg_path = Path(ws) / "channel.json"
    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        if cfg.get("master"):
            try:
                rel = target.resolve().relative_to(Path(ws).resolve()).as_posix()
            except ValueError:  # master outside the workspace: keep it absolute
                rel = str(target.resolve())
            cfg["master"] = rel
            cfg_path.write_text(
                json.dumps(cfg, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8", newline="\n",
            )
            res.config_updated = True
    return res
