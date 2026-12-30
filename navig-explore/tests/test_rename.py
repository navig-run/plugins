"""`navig explore rename` — a Cyrillic, Notion-exported tree becomes clean Latin names.

The fixture is a small copy of what a real persona space looks like: Cyrillic folders, a
Notion title with ``Copy of … (2)``, a dictionary phrase with emoji and hashtags, a beat whose
JSON sidecar holds its own absolute path, a shotlist that points at audio three folders up,
a CSV with backslash paths, an audit log that must NOT be rewritten, and (on Windows) a
junction pointing outside the tree that must never be followed.
"""

from __future__ import annotations

import json
import os
import subprocess

import pytest
from typer.testing import CliRunner

from navig_explore.commands.explore import explore_app
from navig_explore.rename import (
    Entry,
    RenameMap,
    apply,
    clean_title,
    detect_language,
    detect_year,
    plan,
    slugify,
    undo,
    verify,
)

runner = CliRunner()


def build(t):
    (t / "songs/Биты/сгенерировано/kru-schema").mkdir(parents=True)
    (t / "songs/Эпоха-3/Треки").mkdir(parents=True)
    (t / "lyrics/Тексты").mkdir(parents=True)
    (t / "lyrics/Словарь/Фразы").mkdir(parents=True)
    (t / "videoclips/Эпоха-3/clip-01").mkdir(parents=True)
    (t / ".navig/state").mkdir(parents=True)
    (t / ".navig/logs").mkdir(parents=True)
    beat = t / "songs/Биты/сгенерировано/kru-schema/kru-boombap-88bpm-em-01.mp3"
    beat.write_bytes(b"ID3 beat bytes")
    beat.with_suffix(".json").write_text(json.dumps({"file": str(beat)}), encoding="utf-8")
    (t / "songs/Эпоха-3/Треки/b1ch.mp3").write_bytes(b"ID3 b1ch")
    (t / "songs/КАТАЛОГ.md").write_text(
        "[README](Биты/README.md) · `songs/Эпоха-3/Треки/b1ch.mp3`\n", encoding="utf-8")
    (t / "songs/Биты/README.md").write_text(
        "[стиль](../../lyrics/Тексты/Выбежал%20из%20леса.md)\n", encoding="utf-8")
    (t / "lyrics/Тексты/Выбежал из леса.md").write_text(
        "# Выбежал из леса\n\nLanguage: Russian\n\nя выбежал из леса\n", encoding="utf-8")
    (t / "lyrics/Тексты/Copy of Tracteur d espace (2).md").write_text(
        "# Tracteur\n\nCreated: April 16, 2023 5:25 PM\n\nje suis dans le tracteur\n", encoding="utf-8")
    (t / "lyrics/Словарь/Фразы/◾ it's a #death #trap(c).md").write_text("x\n", encoding="utf-8")
    (t / "videoclips/Эпоха-3/clip-01/clip-01.md").write_text(
        '---\naudio: "../../../songs/Эпоха-3/Треки/b1ch.mp3"\n---\n', encoding="utf-8")
    (t / ".navig/state/catalog.csv").write_text("id,file\n1,lyrics\\Тексты\\Выбежал из леса.md\n", encoding="utf-8")
    (t / ".navig/logs/old.csv").write_text("songs/Эпоха-3/Треки/b1ch.mp3\n", encoding="utf-8")


RMAP = RenameMap(
    names={"Биты": "beats", "сгенерировано": "generated", "Эпоха-3": "epoch-3", "Треки": "tracks",
           "Тексты": "texts", "Словарь": "dictionary", "Фразы": "phrases"},
    files={"КАТАЛОГ.md": "CATALOG.md"}, keep=["README.md", "*.json", "*.mp3"],
    words={"kru": "squad"}, tag_globs=["lyrics/**"], lang_globs={"lyrics/Словарь/Фразы/**": "en"},
    exclude=[".navig/**", "outside/**"], rewrite_exclude=[".navig/logs/**"],
)


def test_names():
    assert slugify("Выбежал из леса") == "vybezhal-iz-lesa"
    assert slugify("Cœur Steampunk — été") == "coeur-steampunk-ete"
    assert slugify("🐜тупа балдеж🐜") == "tupa-baldezh"
    assert clean_title("Copy of Tracteur d espace (2)") == "Tracteur d espace"
    assert clean_title("Page 1 0123456789abcdef0123456789abcdef") == "Page 1"
    assert clean_title("◾ Дзинь") == "Дзинь"
    assert detect_language("Language: French\n\nbonjour") == "fr"
    assert detect_language("я выбежал из леса") == "ru"
    assert detect_language("the forest and you") == "en"
    assert detect_year("Created: April 16, 2023 5:25 PM") == 2023
    assert detect_year("в 2000ом году") is None  # a year in a lyric is not a date
    assert detect_language("J’aimerai liberer ton esprit") == "fr"  # elision + French words
    assert detect_language("Hospital for Souls") == "en"  # Latin, no French signal
    assert detect_language("--- 12 ---") is None


def test_a_leading_underscore_folder_keeps_its_mark(tmp_path):
    (tmp_path / "_Прочее").mkdir()
    (tmp_path / "_Прочее" / "x.txt").write_text("x", encoding="utf-8")
    entries = plan(tmp_path, RenameMap())
    assert {e.src: e.dst for e in entries}["_Прочее"] == "_prochee"


def test_plan_apply_verify_undo(tmp_path):
    build(tmp_path)
    entries = plan(tmp_path, RMAP)
    got = {e.src: e.dst for e in entries if e.changes}
    assert got["lyrics/Тексты/Выбежал из леса.md"] == "lyrics/texts/ru--vybezhal-iz-lesa.md"
    assert got["lyrics/Тексты/Copy of Tracteur d espace (2).md"] == "lyrics/texts/fr-2023--tracteur-d-espace.md"
    assert got["lyrics/Словарь/Фразы/◾ it's a #death #trap(c).md"] == "lyrics/dictionary/phrases/en--its-a-death-trap-c.md"
    assert got["songs/Биты/сгенерировано/kru-schema/kru-boombap-88bpm-em-01.mp3"] == \
        "songs/beats/generated/squad-schema/squad-boombap-88bpm-em-01.mp3"
    assert got["songs/КАТАЛОГ.md"] == "songs/CATALOG.md"
    assert not any(e.src.startswith(".navig") for e in entries)

    logs = tmp_path / ".navig/logs/rename"
    res = apply(tmp_path, entries, logs, RMAP)
    assert res.errors == [] and res.moved == 9
    assert (tmp_path / "songs/CATALOG.md").read_text(encoding="utf-8").strip() == \
        "[README](beats/README.md) · `songs/epoch-3/tracks/b1ch.mp3`"
    assert "(../../lyrics/texts/ru--vybezhal-iz-lesa.md)" in (tmp_path / "songs/beats/README.md").read_text(encoding="utf-8")
    assert '"../../../songs/epoch-3/tracks/b1ch.mp3"' in (tmp_path / "videoclips/epoch-3/clip-01/clip-01.md").read_text(encoding="utf-8")
    assert "lyrics\\texts\\ru--vybezhal-iz-lesa.md" in (tmp_path / ".navig/state/catalog.csv").read_text(encoding="utf-8")
    side = json.loads((tmp_path / "songs/beats/generated/squad-schema/squad-boombap-88bpm-em-01.json").read_text(encoding="utf-8"))
    assert side["file"].endswith(os.path.join("songs", "beats", "generated", "squad-schema", "squad-boombap-88bpm-em-01.mp3"))
    # The audit log is history — never rewritten.
    assert (tmp_path / ".navig/logs/old.csv").read_text(encoding="utf-8") == "songs/Эпоха-3/Треки/b1ch.mp3\n"

    report = verify(tmp_path, logs, RMAP)
    assert report["ok"], report

    back = undo(tmp_path, logs)
    assert back["moved_back"] == 9
    assert (tmp_path / "lyrics/Тексты/Выбежал из леса.md").exists()
    assert (tmp_path / "songs/КАТАЛОГ.md").read_text(encoding="utf-8").startswith("[README](Биты/README.md)")
    assert not (tmp_path / "songs/beats").exists()


def test_a_move_under_a_new_prefix_is_rewritten_exactly_once(tmp_path):
    # songs/x.mp3 -> .media/songs/x.mp3: the new path *contains* the old one, so a second pass
    # over the text used to find `songs/x.mp3` again and write `.media/.media/songs/x.mp3`.
    (tmp_path / "songs").mkdir()
    (tmp_path / "songs/x.mp3").write_bytes(b"ID3 x")
    (tmp_path / "videoclips/c").mkdir(parents=True)
    (tmp_path / "videoclips/c/c.md").write_text('audio: "../../songs/x.mp3"\n', encoding="utf-8")
    (tmp_path / "CATALOG.md").write_text(
        f"`songs/x.mp3` · `{tmp_path.as_posix()}/songs/x.mp3`\n", encoding="utf-8")
    entries = [Entry("file", "songs/x.mp3", ".media/songs/x.mp3")]
    res = apply(tmp_path, entries, tmp_path / "logs", RenameMap())
    assert res.errors == []
    clip = (tmp_path / "videoclips/c/c.md").read_text(encoding="utf-8")
    cat = (tmp_path / "CATALOG.md").read_text(encoding="utf-8")
    assert clip == 'audio: "../../.media/songs/x.mp3"\n'
    assert cat == f"`.media/songs/x.mp3` · `{tmp_path.as_posix()}/.media/songs/x.mp3`\n"
    assert ".media/.media" not in clip + cat


def test_a_bare_file_relative_path_in_quotes_follows_its_file(tmp_path):
    # `image="footage/a.mp4"` names a file next to the shot list without ./ — it was never
    # rewritten, so a moved clip silently lost its footage.
    (tmp_path / "videoclips/c/footage").mkdir(parents=True)
    (tmp_path / "videoclips/c/footage/a.mp4").write_bytes(b"mp4")
    (tmp_path / "videoclips/c/c.md").write_text(
        '[shot: image="footage/a.mp4" secs=1]\nsee footage/a.mp4 in prose\n', encoding="utf-8")
    entries = [Entry("file", "videoclips/c/footage/a.mp4", ".media/videoclips/c/footage/a.mp4")]
    apply(tmp_path, entries, tmp_path / "logs", RenameMap())
    text = (tmp_path / "videoclips/c/c.md").read_text(encoding="utf-8")
    assert '[shot: image="../../.media/videoclips/c/footage/a.mp4" secs=1]' in text
    assert "see footage/a.mp4 in prose" in text  # unquoted prose is not a path — left alone


def test_a_rel_path_made_bare_by_a_move_is_not_retargeted(tmp_path):
    # old/doc.md -> doc.md turns "../assets/a.mp4" into "assets/a.mp4". The bare-token pass ran
    # over that output and resolved it against old/ again — onto the unrelated old/assets/a.mp4.
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/a.mp4").write_bytes(b"root asset")
    (tmp_path / "old/assets").mkdir(parents=True)
    (tmp_path / "old/assets/a.mp4").write_bytes(b"other asset")
    (tmp_path / "old/doc.md").write_text('src="../assets/a.mp4"\n', encoding="utf-8")
    entries = [Entry("file", "old/doc.md", "doc.md"),
               Entry("file", "old/assets/a.mp4", "x/other.mp4")]
    res = apply(tmp_path, entries, tmp_path / "logs", RenameMap())
    assert res.errors == []
    assert (tmp_path / "doc.md").read_text(encoding="utf-8") == 'src="assets/a.mp4"\n'


def test_a_failed_move_leaves_its_references_alone(tmp_path):
    # The destination appeared after planning, so the move is refused — but the rewrite pass
    # still used the full plan and pointed doc.md at a b.mp4 that is not the moved clip.
    (tmp_path / "a.mp4").write_bytes(b"clip")
    (tmp_path / "b.mp4").write_bytes(b"someone else")
    (tmp_path / "doc.md").write_text('src="./a.mp4" `a.mp4`\n', encoding="utf-8")
    res = apply(tmp_path, [Entry("file", "a.mp4", "b.mp4")], tmp_path / "logs", RenameMap())
    assert len(res.errors) == 1 and res.moved == 0
    assert (tmp_path / "doc.md").read_text(encoding="utf-8") == 'src="./a.mp4" `a.mp4`\n'
    assert res.rewritten_files == 0


def test_collisions_get_a_suffix_not_an_overwrite(tmp_path):
    (tmp_path / "lyrics/Тексты").mkdir(parents=True)
    (tmp_path / "lyrics/Тексты/Сегодня.md").write_text("я\n", encoding="utf-8")
    (tmp_path / "lyrics/Тексты/Сегодня (1).md").write_text("я тоже\n", encoding="utf-8")
    entries = plan(tmp_path, RenameMap(names={"Тексты": "texts"}, tag_globs=["lyrics/**"]))
    dsts = sorted(e.dst for e in entries if e.kind == "file")
    assert dsts == ["lyrics/texts/ru--segodnya-2.md", "lyrics/texts/ru--segodnya.md"]


@pytest.mark.skipif(os.name != "nt", reason="junctions are a Windows thing")
def test_a_junction_is_never_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Секрет.txt").write_text("не трогать", encoding="utf-8")
    inside = tmp_path / "space"
    inside.mkdir()
    subprocess.run(["cmd", "/c", "mklink", "/J", str(inside / ".media"), str(outside)], capture_output=True, check=True)
    (inside / "Папка").mkdir()
    entries = plan(inside, RenameMap())
    assert all(".media" not in e.src for e in entries)
    assert (outside / "Секрет.txt").exists()


def test_cli_plan_then_apply_requires_yes(tmp_path):
    build(tmp_path)
    import yaml

    m = tmp_path / "map.yaml"
    m.write_text(yaml.safe_dump({
        "names": RMAP.names, "files": RMAP.files, "keep": RMAP.keep, "words": RMAP.words,
        "tag": {"globs": RMAP.tag_globs, "lang_globs": RMAP.lang_globs},
        "exclude": RMAP.exclude, "rewrite_exclude": RMAP.rewrite_exclude,
    }, allow_unicode=True), encoding="utf-8")
    r = runner.invoke(explore_app, ["rename", "plan", str(tmp_path), "--map", str(m), "--json"])
    assert r.exit_code == 0, r.output
    summary = json.loads(r.output)
    assert summary["files"] == 9 and summary["non_latin_left"] == []
    r = runner.invoke(explore_app, ["rename", "apply", str(tmp_path), "--plan", summary["plan"], "--map", str(m)])
    assert r.exit_code == 2 and (tmp_path / "songs/Биты").exists()
    logs = tmp_path / "logs"
    r = runner.invoke(explore_app, ["rename", "apply", str(tmp_path), "--plan", summary["plan"], "--map", str(m),
                                    "--log-dir", str(logs), "--yes"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(explore_app, ["rename", "verify", str(tmp_path), "--log-dir", str(logs), "--map", str(m), "--json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["ok"] is True


def test_a_case_only_folder_rename_really_changes_the_case(tmp_path):
    """On a case-insensitive disk the lowercase target "already exists" — it is the old folder.

    Found on a real run: brand/1gQwERagObo kept its capitals while every file inside moved.
    """
    (tmp_path / "Brand" / "IMG_01").mkdir(parents=True)
    (tmp_path / "Brand" / "IMG_01" / "Note.md").write_text("x", encoding="utf-8")
    logs = tmp_path / "logs"
    rmap = RenameMap(exclude=["logs/**"])
    entries = plan(tmp_path, rmap)
    res = apply(tmp_path, entries, logs, rmap)
    assert res.errors == []
    names = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if "logs" not in p.parts}
    assert "brand/img-01/note.md" in names, names
    assert verify(tmp_path, logs, rmap)["ok"]
    undo(tmp_path, logs)
    back = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if "logs" not in p.parts}
    assert "Brand/IMG_01/Note.md" in back, back


def _case_sensitive_dir(path):
    """A directory whose names are case-sensitive (native on Linux; per-dir flag on Windows)."""
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        subprocess.run(["fsutil.exe", "file", "setCaseSensitiveInfo", str(path), "enable"],
                       capture_output=True, check=False)
    (path / "Probe").mkdir()
    sensitive = not (path / "probe").exists()
    (path / "Probe").rmdir()
    if not sensitive:
        pytest.skip("no case-sensitive directory available on this machine")
    return path


def test_a_case_only_folder_rename_on_a_case_sensitive_disk(tmp_path):
    """There the file moves create a DISTINCT lowercase folder; the case pass used to rename the
    old one to `brand.__case__` and fail replacing the non-empty new one."""
    root = _case_sensitive_dir(tmp_path / "cs")
    (root / "Brand" / "IMG_01").mkdir(parents=True)
    (root / "Brand" / "IMG_01" / "Note.md").write_text("x", encoding="utf-8")
    rmap = RenameMap(exclude=["logs/**"])
    res = apply(root, plan(root, rmap), root / "logs", rmap)
    assert res.errors == [] and res.left_behind == []
    names = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if "logs" not in p.parts)
    assert names == ["brand", "brand/img-01", "brand/img-01/note.md"], names


def test_the_map_file_is_never_rewritten(tmp_path):
    (tmp_path / "Тексты").mkdir()
    (tmp_path / "Тексты" / "a.md").write_text("x", encoding="utf-8")
    ops = tmp_path / "ops"
    ops.mkdir()
    m = ops / "map.yaml"
    m.write_text('names: {"Тексты": texts}\ntag: {globs: ["Тексты/**"]}\nexclude: ["ops/**", "logs/**"]\n',
                 encoding="utf-8")
    before = m.read_text(encoding="utf-8")
    rmap = RenameMap.load(m, tmp_path)
    apply(tmp_path, plan(tmp_path, rmap), tmp_path / "logs", rmap)
    assert m.read_text(encoding="utf-8") == before


def test_an_escaped_hash_in_a_link_is_part_of_the_file_name(tmp_path):
    # `foo%23bar.md` names `foo#bar.md`; decoding before splitting off the fragment turned it
    # into the file `foo` with the anchor `#bar.md`, so the link was never rewritten.
    from navig_explore.rename import rewrite_text

    text, changes = rewrite_text("[x](foo%23bar.md#top)", file_old="doc.md", file_new="doc.md",
                                 mapping={"foo#bar.md": "foo-bar.md"}, root=tmp_path,
                                 old_exists={"foo#bar.md", "doc.md"})
    assert text == "[x](foo-bar.md#top)", text
    assert changes


def test_a_posix_file_uri_follows_its_file():
    # On POSIX the absolute form starts with `/`; the mid-path guard rejected the `/` before it
    # in `file:///tmp/root/...`, so the URI kept pointing at the moved source.
    from pathlib import PurePosixPath

    from navig_explore.rename import rewrite_text

    text, _ = rewrite_text("see file:///tmp/root/songs/x.mp3 now", file_old="doc.md",
                           file_new="doc.md", mapping={"songs/x.mp3": ".media/songs/x.mp3"},
                           root=PurePosixPath("/tmp/root"), old_exists={"songs/x.mp3"})
    assert text == "see file:///tmp/root/.media/songs/x.mp3 now", text


def test_a_map_file_inside_a_renamed_folder_is_never_rewritten(tmp_path):
    # The map moved with its folder (Операции/ -> operatsii/), so comparing its NEW path with
    # the map's original path missed it and its old-name keys were rewritten.
    (tmp_path / "Тексты").mkdir()
    (tmp_path / "Тексты" / "a.md").write_text("x", encoding="utf-8")
    ops = tmp_path / "Операции"
    ops.mkdir()
    m = ops / "map.yaml"
    body = 'names: {"Тексты": texts}\nexclude: ["logs/**"]\n'
    m.write_text(body, encoding="utf-8")
    rmap = RenameMap.load(m, tmp_path)
    entries = plan(tmp_path, rmap)
    moved = next(e.dst for e in entries if e.src == "Операции/map.yaml")
    res = apply(tmp_path, entries, tmp_path / "logs", rmap)
    assert res.errors == []
    assert (tmp_path / moved).read_text(encoding="utf-8") == body


def test_verify_finds_a_leftover_reference_to_a_renamed_latin_path(tmp_path):
    # Only non-Latin sources were probed, so a stale `Copy of a.md` reference passed verify.
    (tmp_path / "songs").mkdir()
    (tmp_path / "songs/x.mp3").write_bytes(b"ID3 x")
    (tmp_path / "Copy of a.md").write_text("a", encoding="utf-8")
    rmap = RenameMap(exclude=["logs/**"])
    entries = [Entry("file", "Copy of a.md", "a.md"),
               Entry("file", "songs/x.mp3", ".media/songs/x.mp3")]
    logs = tmp_path / "logs"
    assert apply(tmp_path, entries, logs, rmap).errors == []
    (tmp_path / "index.md").write_text("`.media/songs/x.mp3`\n", encoding="utf-8")
    assert verify(tmp_path, logs, rmap)["ok"]  # the new path containing the old is not a hit
    (tmp_path / "notes.md").write_text("see `Copy of a.md`\n", encoding="utf-8")
    rep = verify(tmp_path, logs, rmap)
    assert not rep["ok"]
    assert rep["old_path_references"] == ["notes.md: Copy of a.md"], rep["old_path_references"]


def test_names_programs_look_up_are_left_alone(tmp_path):
    for name in (".gitignore", ".env", "README.md", "vite.config.ts", "Dockerfile", "My Notes - Copy.txt",
                 "node_modules/My Pkg/Index.js", ".git/HEAD", ".github/My File.md"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    moved = {e.src: e.dst for e in plan(tmp_path, RenameMap()) if e.kind == "file" and e.changes}
    assert moved == {"My Notes - Copy.txt": "my-notes.txt", ".github/My File.md": ".github/my-file.md"}


def test_date_prefix_and_drop_words_are_opt_in(tmp_path):
    for name in ("IMG Trip 20240131.jpg", "Scan 05.02.2023.pdf", "Build 12345678.txt"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    plain = {e.src: e.dst for e in plan(tmp_path, RenameMap())}
    assert plain["IMG Trip 20240131.jpg"] == "img-trip-20240131.jpg"
    ruled = {e.src: e.dst for e in plan(tmp_path, RenameMap(date_prefix=True, drop_words=["img", "scan"]))}
    assert ruled == {"IMG Trip 20240131.jpg": "2024-01-31-trip.jpg",
                     "Scan 05.02.2023.pdf": "2023-02-05.pdf", "Build 12345678.txt": "build-12345678.txt"}


def test_a_file_that_keeps_its_name_is_not_displaced_by_a_copy(tmp_path):
    for name in ("report.txt", "report - Copy.txt", "docs/x.txt", "docs - Copy/y.txt"):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(name, encoding="utf-8")
    moved = {e.src: e.dst for e in plan(tmp_path, RenameMap())}
    assert moved["report.txt"] == "report.txt"
    assert moved["report - Copy.txt"].startswith("report-")
    assert moved["docs"] == "docs" and moved["docs/x.txt"] == "docs/x.txt"
    assert moved["docs - Copy"] != "docs"
    assert len({d.lower() for d in moved.values()}) == len(moved)


def test_a_folder_held_for_a_moment_is_still_renamed(tmp_path, monkeypatch):
    from navig_explore import rename

    (tmp_path / "Old").mkdir()
    real, refusals = os.replace, [1, 2]

    def held(src, dst):
        if refusals:
            refusals.pop()
            raise PermissionError(5, "Access is denied")
        real(src, dst)

    monkeypatch.setattr(rename.os, "replace", held)
    rename._replace(tmp_path / "Old", tmp_path / "New")
    assert (tmp_path / "New").is_dir()
