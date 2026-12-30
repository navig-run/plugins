"""The library index — active/previous bookkeeping is the part a user notices most."""

from __future__ import annotations

from pathlib import Path

import pytest

from navig_generate.wallpaper import library


@pytest.fixture(autouse=True)
def isolated_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "navigdata"
    monkeypatch.setenv("NAVIG_DATA_DIR", str(root))
    return root


def _file(name: str = "a.png") -> Path:
    path = library.data_root() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not really a png")
    return path


def test_data_root_follows_navig_data_dir(isolated_library: Path) -> None:
    assert library.data_root() == isolated_library / "wallpapers"


def test_empty_index_is_well_formed() -> None:
    data = library.load()
    assert data["active"] is None and data["previous"] is None and data["items"] == []


def test_set_active_demotes_the_previous_one() -> None:
    first, second = _file("first.png"), _file("second.png")
    library.set_active(first, width=10, height=10, style="fill")
    library.set_active(second, width=10, height=10, style="fit")
    assert library.active()["path"] == str(second.resolve())
    assert library.previous()["path"] == str(first.resolve())
    assert library.active()["style"] == "fit"


def test_items_newest_first_and_skip_deleted_files() -> None:
    a, b = _file("a.png"), _file("b.png")
    library.set_active(a)
    library.set_active(b)
    a.unlink()  # hand-deleted: must not be offered as restorable
    rows = library.items()
    assert [Path(r["path"]).name for r in rows] == ["b.png"]


def test_target_for_names_the_file_after_the_prompt() -> None:
    target = library.target_for("Schema Grid at night!")
    assert target.name.startswith("schema-grid-at-night-")
    assert target.suffix == ".png"
    assert target.parent == library.data_root()


def test_slug_is_filesystem_safe() -> None:
    assert library.slug("  ") == "wallpaper"
    assert library.slug("a/b\\c:d") == "a-b-c-d"


def test_index_write_is_atomic_enough_to_survive_a_bad_read() -> None:
    library.save({"schema": 1, "active": None, "previous": None, "items": []})
    library.index_path().write_text("{not json", encoding="utf-8")
    assert library.load()["items"] == []  # corrupt index degrades, never raises

