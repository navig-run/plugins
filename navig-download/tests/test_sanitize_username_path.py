"""sanitize_username must produce a filesystem-safe path segment.

Its result is joined onto output_dir and passed to os.makedirs / yt-dlp outtmpl,
so a username carrying a path separator or '..' must not escape the output dir
(a crafted/agent-supplied handle would otherwise create dirs and write files
outside it).
"""

from __future__ import annotations

import os

import pytest

from navig_download.downloader.main import sanitize_username


def test_strips_at_prefix_and_whitespace():
    assert sanitize_username("@alice") == "alice"
    assert sanitize_username("  @alice  ") == "alice"


def test_preserves_a_legit_handle():
    # Real TikTok handles are [A-Za-z0-9._] — untouched.
    assert sanitize_username("user.name_123") == "user.name_123"


def test_path_separators_are_neutralised():
    assert "/" not in sanitize_username("a/b/c")
    assert "\\" not in sanitize_username("a\\b\\c")
    assert sanitize_username("../../evil") == "evil"
    assert sanitize_username("/etc/passwd") == "etc_passwd"


def test_traversal_only_segment_raises():
    # "..", ".", "/" etc. reduce to empty → refused rather than becoming a blank dir.
    for bad in ("..", ".", "/", "\\", "...", "   /  "):
        with pytest.raises(ValueError):
            sanitize_username(bad)


def test_empty_raises():
    for bad in ("", "   "):
        with pytest.raises(ValueError):
            sanitize_username(bad)


def test_result_can_never_escape_output_dir(tmp_path):
    out = os.path.abspath(str(tmp_path / "downloads"))
    for evil in ("../../../../etc", "..\\..\\windows", "/etc/passwd", "a/../../b", "@../x"):
        seg = sanitize_username(evil)
        joined = os.path.abspath(os.path.join(out, seg))
        # commonpath == out proves the join stayed inside the output dir.
        assert os.path.commonpath([out, joined]) == out, (evil, seg, joined)


# ── the URL-derived video id (the outtmpl file stem) ─────────────────────────

def test_video_id_cannot_escape_the_folder_on_windows():
    r"""`.../video/C:\Users\Public\owned` was drive-qualified: ntpath.join dropped
    the folder and yt-dlp wrote outside --out. Checked with ntpath semantics so it
    holds on every host."""
    import ntpath

    from navig_download.downloader.main import sanitize_video_id

    for seg in (r"C:\Users\Public\owned", r"\owned", r"..\..\x", "..", "a/../b",
                "D:owned?x=1"):
        vid = sanitize_video_id(seg)
        joined = ntpath.join(r"out\alice", f"{vid}.mp4")
        assert ntpath.dirname(joined) == r"out\alice", (seg, joined)
        assert ".." not in vid.split("."), (seg, vid)
        assert not vid.startswith("."), (seg, vid)


def test_video_id_keeps_a_real_id():
    from navig_download.downloader.main import sanitize_video_id

    assert sanitize_video_id("7652338755679964436?_r=1") == "7652338755679964436"
    assert sanitize_video_id("") == "video"
