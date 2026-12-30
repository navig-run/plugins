"""`navig audio lyrics` and `navig audio merge` — nothing a person wrote is replaced."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig_audio import audiobook
from navig_audio import lyrics as L
from navig_audio.commands.audio import audio_app

SUNG = "silver rivers running under winter mountains tonight"


def _fake_engine(text: str = SUNG):
    def fake(path, **kwargs):
        words = [{"word": w, "start": i * 1.0, "end": i + 0.9} for i, w in enumerate(text.split())]
        return {"text": text, "language": "en", "words": words,
                "segments": [{"text": text, "start": 0.0, "end": float(len(words))}]}

    return fake


def test_edited_transcript_is_never_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "song.mp3").write_bytes(b"audio")
    monkeypatch.setattr(L, "transcribe_words", _fake_engine())
    cache = tmp_path / "cache"
    first = L.transcribe_all([tmp_path / "song.mp3"], cache)[0]
    edited = Path(first["transcript"])
    edited.write_text("my corrected lyric", encoding="utf-8")
    assert L.transcribe_all([tmp_path / "song.mp3"], cache)[0]["status"] == "skipped"
    again = L.transcribe_all([tmp_path / "song.mp3"], cache, redo=True)[0]
    assert again["transcript"].endswith("song.transcript.2.md")
    assert edited.read_text(encoding="utf-8") == "my corrected lyric"


def test_two_engines_mark_agreement_and_a_failure_does_not_stop_the_batch(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("a.mp3", "b.mp3"):
        (tmp_path / name).write_bytes(name.encode())
    fake = _fake_engine()

    def engine(path, **kwargs):
        if Path(path).name == "a.mp3":
            raise RuntimeError("broken file")
        return fake(path, **kwargs)

    monkeypatch.setattr(L, "transcribe_words", engine)
    results = L.transcribe_all(L.audio_files([tmp_path]), tmp_path / "cache", cloud=True)
    assert [r["status"] for r in results] == ["failed", "written"]
    assert "| ✓ |" in Path(results[1]["transcript"]).read_text(encoding="utf-8")


def test_find_matches_by_phrase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "take.mp3").write_bytes(b"audio")
    (tmp_path / "lyric.md").write_text(f"# Title\n\n{SUNG}\n", encoding="utf-8")
    (tmp_path / "other.md").write_text("completely different words about summer harbour lights\n", encoding="utf-8")
    monkeypatch.setattr(L, "transcribe_words", _fake_engine())
    report = L.find([tmp_path / "lyric.md", tmp_path / "other.md"], [tmp_path / "take.mp3"], tmp_path / "c")
    assert [Path(m["lyric"]).name for m in report["matches"]] == ["lyric.md"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_merge_in_natural_order_keeps_parts(tmp_path: Path) -> None:
    book = tmp_path / "Book"
    book.mkdir()
    for name in ("part 2.mp3", "part 10.mp3"):
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=2", str(book / name)], check=True)
    assert [p.name for p in audiobook.parts_of(book)] == ["part 2.mp3", "part 10.mp3"]
    output = audiobook.merge(book)
    assert output == tmp_path / "Book.mp3" and len(list(book.iterdir())) == 2
    with pytest.raises(audiobook.MergeError, match="already exists"):
        audiobook.merge(book)
    (book / "part 11.mp3").write_bytes(b"")
    result = CliRunner().invoke(audio_app, ["merge", str(book), "--out", str(tmp_path / "o")])
    assert result.exit_code == 1 and not (tmp_path / "o").exists()
