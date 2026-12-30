"""Tests for navig_explore.gallery.

These cover the promises the gallery makes: it is non-destructive, it never lets one
bad image kill the build, its thumbnail cache is reused rather than rebuilt, and
"prune" moves stale entries aside instead of deleting them.
"""
from __future__ import annotations

from pathlib import Path

import shutil

import pytest

from navig_explore import gallery as gal

pytest.importorskip("PIL", reason="thumbnail behaviour needs Pillow")
from PIL import Image  # noqa: E402


def _img(path, size=(64, 48), color=(200, 30, 30), mode="RGB"):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new(mode, size, color if mode == "RGB" else 0).save(path)
    return path


@pytest.fixture
def tree(tmp_path):
    _img(tmp_path / "clients" / "a.png")
    _img(tmp_path / "clients" / "b.jpg")
    _img(tmp_path / "design" / "c.png")
    _img(tmp_path / "loose.png")               # root-level file -> "Root" section
    (tmp_path / "notes.txt").write_text("not an image", encoding="utf-8")
    return tmp_path


def test_builds_page_and_groups_by_top_level_folder(tree):
    stats = gal.build_gallery(tree)
    out = tree / "gallery.html"
    assert out.is_file()
    assert stats["images"] == 4                      # 3 in folders + 1 loose
    html = out.read_text(encoding="utf-8")
    for sid in ('id="clients"', 'id="design"', 'id="root"'):
        assert sid in html
    assert "notes.txt" not in html                   # non-image ignored


def test_is_non_destructive(tree):
    before = {p.relative_to(tree) for p in tree.rglob("*") if p.is_file()}
    gal.build_gallery(tree)
    after = {p.relative_to(tree) for p in tree.rglob("*") if p.is_file()}
    assert before <= after                           # nothing removed or renamed
    added = {p.parts[0] for p in after - before}
    assert added <= {"gallery.html", ".mediaexplorer"}


def test_thumbnail_cache_is_reused_on_rebuild(tree):
    first = gal.build_gallery(tree)
    assert first["thumb_made"] == 4 and first["thumb_cached"] == 0
    second = gal.build_gallery(tree)
    assert second["thumb_made"] == 0 and second["thumb_cached"] == 4


def test_a_new_thumbnail_size_is_not_served_the_old_cache(tmp_path):
    _img(tmp_path / "big.png", size=(1600, 1200))
    first = gal.build_gallery(tmp_path, thumb_max=320)
    assert first["thumb_made"] == 1
    second = gal.build_gallery(tmp_path, thumb_max=1000)
    assert second["thumb_made"] == 1 and second["thumb_cached"] == 0
    sizes = sorted(max(Image.open(t).size) for t in
                   (tmp_path / ".mediaexplorer" / "thumbs").glob("*.webp"))
    assert sizes == [320, 1000]


def test_output_on_another_drive_links_by_file_uri(tree, tmp_path, monkeypatch):
    """Windows: --out on C: with media on E: has no relative path; relpath raises."""
    real = gal.os.path.relpath
    out = tmp_path / "elsewhere" / "gallery.html"
    out.parent.mkdir()

    def cross_drive(path, start=None):
        if Path(start).resolve() == out.parent.resolve():
            raise ValueError("path is on mount 'E:', start on mount 'C:'")
        return real(path, start)

    monkeypatch.setattr(gal.os.path, "relpath", cross_drive)
    stats = gal.build_gallery(tree, out)
    assert stats["images"] == 4
    assert 'src="file:' in out.read_text(encoding="utf-8")


def test_an_uncreatable_cache_dir_links_the_originals(tree, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("a file where the cache's parent should be", encoding="utf-8")
    stats = gal.build_gallery(tree, thumbs_dir=blocker / "thumbs")
    assert stats["images"] == 4
    assert stats["thumb_fail"] == 0
    html = (tree / "gallery.html").read_text(encoding="utf-8")
    assert 'src="clients/a.png"' in html


def test_undecodable_file_is_counted_but_left_off_the_page(tree):
    """A file with an image extension that isn't an image (a RAR named .JPG, a carver
    fragment) can't render in a browser either — a tile for it is always broken."""
    (tree / "clients" / "broken.png").write_bytes(b"not a real png")
    (tree / "clients" / "archive.jpg").write_bytes(b"Rar!\x1a\x07\x00" + b"\x00" * 64)

    stats = gal.build_gallery(tree)
    assert stats["thumb_fail"] == 2       # counted, so the operator learns about them...
    assert stats["images"] == 4           # ...but not listed as images
    html = (tree / "gallery.html").read_text(encoding="utf-8")
    assert "broken.png" not in html and "archive.jpg" not in html


def test_a_valid_image_survives_a_cache_write_failure(tree, monkeypatch):
    """Failing to CACHE a good image must fall back to the original, not drop it —
    only an undecodable file is dropped."""
    real = gal.Image.Image.save

    def boom(self, fp, *a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(gal.Image.Image, "save", boom)
    stats = gal.build_gallery(tree)
    monkeypatch.setattr(gal.Image.Image, "save", real)
    assert stats["images"] == 4           # every real image still on the page
    assert stats["thumb_fail"] == 0       # not a decode failure
    assert stats["thumb_orig"] >= 4       # served full-size instead


def test_exotic_mode_image_still_thumbnails(tree):
    """16-bit greyscale (I;16) can't be saved as WEBP directly — mode must be
    normalised BEFORE resizing, or every such file silently loses its thumbnail."""
    _img(tree / "design" / "qr.png", mode="I;16")
    stats = gal.build_gallery(tree)
    assert stats["thumb_fail"] == 0


def test_prune_moves_stale_thumbs_aside_never_deletes(tree):
    gal.build_gallery(tree)
    cache = tree / ".mediaexplorer" / "thumbs"
    orphan = cache / "deadbeef.webp"
    orphan.write_bytes((next(cache.glob("*.webp"))).read_bytes())
    stats = gal.build_gallery(tree, prune=True)
    assert stats["pruned"] == 1
    assert not orphan.exists()
    assert (cache / "_stale" / "deadbeef.webp").is_file()


def test_the_thumbnail_cache_has_exactly_ONE_root(tree):
    """Every cached byte must live under .mediaexplorer/thumbs — including pruned ones.

    Regression: the pruned copy used to sit beside the cache at
    `.mediaexplorer/stale-thumbs`, so the cache had two roots. A cleanup that matched the
    documented `.mediaexplorer/thumbs` path on a real 121k-photo library found 97,748
    files and silently missed 18,852 more. One root makes "remove the thumbnail cache" a
    complete instruction.
    """
    gal.build_gallery(tree)
    cache = tree / ".mediaexplorer" / "thumbs"
    orphan = cache / "deadbeef.webp"
    orphan.write_bytes((next(cache.glob("*.webp"))).read_bytes())
    gal.build_gallery(tree, prune=True)

    side = tree / ".mediaexplorer"
    everywhere = {p.resolve() for p in side.rglob("*.webp")}
    under_cache = {p.resolve() for p in cache.rglob("*.webp")}
    assert everywhere == under_cache, (
        "cached thumbnails found outside .mediaexplorer/thumbs: "
        f"{sorted(str(p) for p in everywhere - under_cache)}"
    )
    # and deleting that one directory really does remove the whole cache
    import shutil
    shutil.rmtree(cache)
    assert not list(side.rglob("*.webp"))


def test_pruning_twice_does_not_re_prune_already_stale_entries(tree):
    """The stale dir now nests inside the cache; iterating must not pick it back up."""
    gal.build_gallery(tree)
    cache = tree / ".mediaexplorer" / "thumbs"
    (cache / "deadbeef.webp").write_bytes((next(cache.glob("*.webp"))).read_bytes())
    first = gal.build_gallery(tree, prune=True)["pruned"]
    second = gal.build_gallery(tree, prune=True)["pruned"]
    assert first == 1
    assert second == 0, "an already-pruned entry was moved again"
    assert (cache / "_stale" / "deadbeef.webp").is_file()


def test_prune_folds_a_legacy_stale_thumbs_dir_into_the_one_root(tree):
    """A library pruned before the upgrade still has `.mediaexplorer/stale-thumbs`; the
    next prune moves it under thumbs/_stale, keeping a colliding name, and removes it."""
    gal.build_gallery(tree)
    cache = tree / ".mediaexplorer" / "thumbs"
    sample = next(cache.glob("*.webp")).read_bytes()
    legacy = tree / ".mediaexplorer" / "stale-thumbs"
    legacy.mkdir()
    (legacy / "old.webp").write_bytes(b"legacy-old")
    (legacy / "dup.webp").write_bytes(b"legacy-dup")
    (cache / "_stale").mkdir()
    (cache / "_stale" / "dup.webp").write_bytes(b"already-there")
    (cache / "orphan.webp").write_bytes(sample)

    stats = gal.build_gallery(tree, prune=True)
    assert stats["pruned"] == 1 and stats["stale_migrated"] == 2
    assert not legacy.exists(), "the second cache root must be gone"
    stale = cache / "_stale"
    assert (stale / "old.webp").read_bytes() == b"legacy-old"
    assert (stale / "dup.webp").read_bytes() == b"already-there"   # never overwritten
    assert (stale / "dup-2.webp").read_bytes() == b"legacy-dup"


def test_macos_appledouble_stubs_are_not_media(tree):
    """`._name.jpg` sidecars from Mac-made zips carry an image extension but hold no
    image data — listing them fills the grid with tiles that can never render."""
    (tree / "clients" / "._a.png").write_bytes(b"\x00\x05\x16\x07 AppleDouble")
    (tree / "._loose.png").write_bytes(b"\x00\x05\x16\x07 AppleDouble")
    macosx = tree / "__MACOSX" / "clients"
    macosx.mkdir(parents=True)
    (macosx / "._b.png").write_bytes(b"\x00\x05\x16\x07 AppleDouble")

    stats = gal.build_gallery(tree)
    assert stats["images"] == 4          # unchanged: the four real images
    assert stats["thumb_fail"] == 0      # and nothing failed trying to render junk
    html = (tree / "gallery.html").read_text(encoding="utf-8")
    assert "._a.png" not in html and "._loose.png" not in html
    assert "__MACOSX" not in html


# ── --recursive: one gallery per subfolder, with a size-aware split ──────────
def test_recursive_builds_one_gallery_per_subfolder_plus_an_index(tree):
    res = gal.build_gallery_tree(tree)
    assert res["galleries"] == 2                       # clients + design
    assert res["images"] == 3                          # the loose root file isn't a subfolder
    for sub in ("clients", "design"):
        assert (tree / sub / "gallery.html").is_file()
    index = Path(res["index"])
    assert index.name == "galleries-index.html"
    html = index.read_text(encoding="utf-8")
    assert 'href="clients/gallery.html"' in html and 'href="design/gallery.html"' in html


def test_recursive_cli_writes_the_index_at_out(tree, tmp_path):
    """Regression: `gallery --recursive --out X` ignored X and wrote under the root."""
    from typer.testing import CliRunner

    from navig_explore.commands.explore import explore_app

    out = tmp_path / "elsewhere" / "all.html"
    res = CliRunner().invoke(explore_app, ["gallery", str(tree), "--recursive", "--out", str(out)])
    assert res.exit_code == 0, res.output
    assert out.is_file() and not (tree / "galleries-index.html").exists()
    assert 'href="../clients/gallery.html"' in out.read_text(encoding="utf-8")


def test_recursive_cli_serves_the_index_with_serve(tree, monkeypatch):
    """Regression: `gallery --recursive --serve` returned before starting any server."""
    from typer.testing import CliRunner

    from navig_explore.commands.explore import explore_app

    calls = []
    monkeypatch.setattr(gal, "serve_gallery", lambda out, root, **kw: calls.append((out, root, kw)))
    res = CliRunner().invoke(explore_app, ["gallery", str(tree), "--recursive", "--serve",
                                           "--lan", "--port", "9123"])
    assert res.exit_code == 0, res.output
    assert len(calls) == 1
    out, root, kw = calls[0]
    assert out.name == "galleries-index.html" and root == tree
    assert kw == {"port": 9123, "lan": True, "open_browser": False}


def test_recursive_splits_a_folder_that_is_too_big_into_its_children(tmp_path):
    """The reason this exists: a 97k-image folder must not become one document."""
    for year in ("2009", "2010"):
        for i in range(3):
            _img(tmp_path / "by-date" / year / f"{i}.png")
    _img(tmp_path / "small" / "a.png")

    res = gal.build_gallery_tree(tmp_path, split_over=5)   # by-date has 6 > 5
    labels = [lbl for lbl, _ in res["built"]]
    assert "by-date/2009" in labels and "by-date/2010" in labels
    assert "by-date" not in labels                          # expanded, not galleryized
    assert "small" in labels                                # under the threshold: left whole
    assert not (tmp_path / "by-date" / "gallery.html").exists()


def test_recursive_ignores_folders_of_empty_stubs(tmp_path):
    """A folder of 0-byte images is no gallery, and stubs never count toward split_over."""
    (tmp_path / "stubs").mkdir()
    for i in range(3):
        (tmp_path / "stubs" / f"{i}.jpg").write_bytes(b"")
    _img(tmp_path / "real" / "y" / "a.png")
    for i in range(6):
        (tmp_path / "real" / "y" / f"stub{i}.jpg").write_bytes(b"")
    _img(tmp_path / "real" / "z" / "b.png")
    res = gal.build_gallery_tree(tmp_path, split_over=5)
    labels = [lbl for lbl, _ in res["built"]]
    assert labels == ["real"]                               # 2 real images: not split
    assert not (tmp_path / "stubs" / "gallery.html").exists()


def test_recursive_leaves_a_big_folder_whole_when_it_has_no_subfolders(tmp_path):
    """Nothing to split into — one big page beats no page at all."""
    for i in range(6):
        _img(tmp_path / "flat" / f"{i}.png")
    res = gal.build_gallery_tree(tmp_path, split_over=2)
    assert [lbl for lbl, _ in res["built"]] == ["flat"]


def test_recursive_skips_empty_and_hidden_folders(tree):
    (tree / "empty").mkdir()
    (tree / ".hidden").mkdir()
    _img(tree / ".hidden" / "x.png")
    res = gal.build_gallery_tree(tree)
    labels = [lbl for lbl, _ in res["built"]]
    assert "empty" not in labels and ".hidden" not in labels


def test_recursive_reports_progress_per_gallery(tree):
    seen = []
    gal.build_gallery_tree(tree, on_progress=lambda lbl, s: seen.append((lbl, s["images"])))
    assert sorted(seen) == [("clients", 2), ("design", 1)]


def test_zero_byte_media_is_skipped(tree):
    """An interrupted download leaves 0-byte files with real extensions. They can never
    render, so listing them fills the grid with broken tiles — one asset folder was
    5,779 of them (99.9% of that folder)."""
    (tree / "clients" / "empty.png").touch()
    (tree / "empty-loose.jpg").touch()
    (tree / "clients" / "empty.mp4").touch()

    stats = gal.build_gallery(tree)
    assert stats["images"] == 4          # the four real images, unchanged
    assert stats["videos"] == 0          # the empty video is not listed either
    assert stats["thumb_fail"] == 0
    html = (tree / "gallery.html").read_text(encoding="utf-8")
    assert "empty.png" not in html and "empty-loose.jpg" not in html


def test_page_carries_what_a_staleness_warning_needs(tree):
    """A gallery stores paths relative to itself, so a reorg turns every tile into a
    broken image. The page can't stat the filesystem over file://, but it can notice its
    own images failing — and needs the build date + root to tell the user how to fix it."""
    gal.build_gallery(tree)
    html = (tree / "gallery.html").read_text(encoding="utf-8")
    assert 'data-generated="' in html
    assert 'id="stale"' in html
    # the handler must use capture (error does not bubble) and ignore the lightbox img
    assert "'error'" in html and "true);   // capture" in html
    assert "lb-img" in html
    # ...but only while it has no src: a moved ORIGINAL fails only in the lightbox (tiles
    # load cached thumbs), so an unconditional exclusion would hide exactly that case
    assert "el.id==='lb-img') return" not in html
    assert "el.id==='lb-img' && !el.getAttribute('src')" in html
    # tells the user the exact fix: the command that rewrites THIS page — not --recursive,
    # which builds a tree of other pages and leaves this one stale
    assert "regenCommand(body, location.href)" in html
    assert "--recursive" not in html


def _regen(page, href=None):
    """The command the page itself would show, computed by its own script."""
    import html as _html
    import json
    import re
    import subprocess

    text = page.read_text(encoding="utf-8")
    fn = text[text.index("function regenCommand(") : text.index("(function(){\n  var body=document.body, box")]
    attrs = {k: _html.unescape(v) for k, v in re.findall(r'(data-\w+)="([^"]*)"', text[text.index("<body") :][:2000].split(">")[0])}
    js = (f"{fn}\nconst a={json.dumps(attrs)};"
          f"process.stdout.write(regenCommand({{getAttribute:k=>k in a?a[k]:null}},{json.dumps(href or page.as_uri())}))")
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


@needs_node
def test_regen_hint_names_the_folder_the_page_describes(tree, tmp_path):
    gal.build_gallery(tree)
    assert _regen(tree / "gallery.html") == f"{gal.CMD} gallery {tree}"
    out = tmp_path / "pages" / "g.html"
    gal.build_gallery(tree, out)
    assert _regen(out) == f"{gal.CMD} gallery {tree} --out {out}"
    gal.build_gallery_tree(tree)
    assert _regen(tree / "clients" / "gallery.html") == f"{gal.CMD} gallery {tree / 'clients'}"


@needs_node
def test_regen_hint_quotes_a_root_with_spaces(tmp_path):
    root = tmp_path / "My Photos"
    _img(root / "a.png")
    gal.build_gallery(root)
    quote = '"' if gal.os.name == "nt" else "'"
    assert _regen(root / "gallery.html") == f"{gal.CMD} gallery {quote}{root}{quote}"


@needs_node
def test_regen_hint_on_a_served_page_asks_for_the_folder(tree):
    gal.build_gallery(tree)
    got = _regen(tree / "gallery.html", "https://share.example/g/gallery.html")
    assert got == f"{gal.CMD} gallery <this folder>"


def test_a_shared_page_never_names_where_it_was_built(tree, tmp_path):
    """The page is sent to other people; an absolute root names the user and their folders."""
    import html as _html
    from urllib.parse import unquote

    out = tmp_path / "pages" / "g.html"
    gal.build_gallery(tree)
    gal.build_gallery(tree, out)
    for page in (tree / "gallery.html", out):
        text = unquote(_html.unescape(page.read_text(encoding="utf-8"))).replace("\\", "/")
        assert tree.as_posix() not in text
        assert tmp_path.as_posix() not in text


def test_rejects_non_directory(tmp_path):
    f = tmp_path / "x.txt"
    f.write_text("hi", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        gal.build_gallery(f)


# ── caller hooks: one engine, callers inject their own structure ─────────────
def test_explicit_sections_override_discovery(tree):
    stats = gal.build_gallery(
        tree, sections=[("Only Design", "design")], include_root=False)
    html = (tree / "gallery.html").read_text(encoding="utf-8")
    assert stats["images"] == 1
    assert 'id="only-design"' in html
    assert 'id="clients"' not in html and 'id="root"' not in html


def test_extra_sections_render_first_and_share_the_thumb_cache(tree):
    seen = {}

    def curated(ctx):
        src = tree / "clients" / "a.png"
        seen["thumb"] = ctx.thumb_href(src)     # same cache as the scanned sections
        card = (f'<div class="pcard"><a class="lb" href="{ctx.rel_href(src)}" '
                f'data-cap="Hero"><img src="{seen["thumb"]}" alt=""></a>'
                f'<div class="pbody"><b>Hero</b></div></div>')
        return [gal.ExtraSection(id="curated", label="Curated",
                                 html=f'<div class="pgrid">{card}</div>', count=1)]

    stats = gal.build_gallery(tree, extra_sections=curated)
    html = (tree / "gallery.html").read_text(encoding="utf-8")
    assert stats["extra_sections"] == 1
    assert html.index('id="curated"') < html.index('id="clients"')   # pinned to the top
    assert ".mediaexplorer/thumbs" in seen["thumb"].replace("\\", "/")
    # a curated card must be reachable by the lightbox + filter
    assert 'class="pcard"' in html and 'class="lb"' in html


def test_extra_sections_accepts_a_plain_sequence(tree):
    stats = gal.build_gallery(
        tree, extra_sections=[gal.ExtraSection("x", "X", "<div class='grid'></div>", 3)])
    assert stats["extra_sections"] == 1
    assert 'id="x"' in (tree / "gallery.html").read_text(encoding="utf-8")


def test_thumbs_and_stale_dirs_can_be_relocated(tree, tmp_path):
    cache, stale = tmp_path / "cache", tmp_path / "stale"
    gal.build_gallery(tree, thumbs_dir=cache, stale_dir=stale)
    assert any(cache.glob("*.webp"))
    assert not (tree / ".mediaexplorer" / "thumbs").exists()
    (cache / "orphan.webp").write_bytes(next(cache.glob("*.webp")).read_bytes())
    stats = gal.build_gallery(tree, thumbs_dir=cache, stale_dir=stale, prune=True)
    assert stats["pruned"] == 1 and (stale / "orphan.webp").is_file()


# ── caps must never be silent ────────────────────────────────────────────────
def test_max_per_section_caps_and_says_so(tree):
    for i in range(5):
        _img(tree / "clients" / f"extra{i}.png")
    stats = gal.build_gallery(tree, max_per_section=2)
    assert stats["capped"]["clients"] == (2, 7)
    assert stats["dropped"] == 5
    assert "capped at 2" in (tree / "gallery.html").read_text(encoding="utf-8")


def test_no_cap_reports_nothing_dropped(tree):
    stats = gal.build_gallery(tree)
    assert stats["capped"] == {} and stats["dropped"] == 0


# ── serve: the served root must contain BOTH the page and the media ──────────
def test_serve_root_is_the_common_ancestor(tmp_path):
    root = tmp_path / "lib"
    (root / "sub").mkdir(parents=True)
    out = root / "sub" / "gallery.html"
    out.write_text("x", encoding="utf-8")
    # page sits below the library -> serve the library, so ../images/x.jpg resolves
    assert gal._serve_root(out, root) == root.resolve()


def test_serve_falls_back_when_the_preferred_port_is_unusable(tree, monkeypatch):
    """Windows/Hyper-V reserve whole port ranges, so a fixed default cannot be trusted:
    with no explicit --port we must retry rather than fail."""
    gal.build_gallery(tree)
    tried: list[int] = []

    class FakeServer:
        server_address = ("127.0.0.1", 54321)

        def __init__(self, addr, _handler):
            tried.append(addr[1])
            if addr[1] != 0:              # pretend every named port is reserved
                raise OSError(10013, "forbidden by its access permissions")

        def serve_forever(self):
            raise KeyboardInterrupt      # stop immediately

        def server_close(self):
            pass

    # patch where it is *used* — navig.http_bind imported the name at module load,
    # so patching http.server would bind a real socket and block in serve_forever()
    monkeypatch.setattr("navig.http_bind.ThreadingHTTPServer", FakeServer)
    gal.serve_gallery(tree / "gallery.html", tree, open_browser=False)
    assert tried == [gal.DEFAULT_PORT, 0]   # preferred first, then OS-assigned


def test_serve_reports_clearly_when_an_explicit_port_is_taken(tree, monkeypatch):
    gal.build_gallery(tree)

    class Boom:
        def __init__(self, *_a, **_k):
            raise OSError(10048, "address already in use")

    monkeypatch.setattr("navig.http_bind.ThreadingHTTPServer", Boom)  # patch at the use site
    with pytest.raises(gal.GalleryServeError, match="9999"):
        gal.serve_gallery(tree / "gallery.html", tree, port=9999, open_browser=False)


def test_serve_root_falls_back_when_page_is_elsewhere(tmp_path):
    root = tmp_path / "lib"
    root.mkdir()
    out = tmp_path / "elsewhere" / "gallery.html"
    out.parent.mkdir()
    out.write_text("x", encoding="utf-8")
    assert gal._serve_root(out, root) == tmp_path.resolve()


def _link_dir(link: Path, target: Path) -> None:
    """A directory symlink, or a junction where Windows will not grant symlinks."""
    import os
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        _winapi = pytest.importorskip("_winapi")
        _winapi.CreateJunction(str(target), str(link))


def test_served_folder_never_follows_a_link_outside_it(tmp_path):
    """`--lan` serves unauthenticated: a symlink/junction under the folder must not expose
    what it points at, while the folder's own files are still served."""
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    base, outside = tmp_path / "served", tmp_path / "secret"
    base.mkdir(), outside.mkdir()
    (base / "ok.txt").write_text("public", encoding="utf-8")
    (outside / "key.txt").write_text("private", encoding="utf-8")
    _link_dir(base / "escape", outside)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), gal._contained_handler(base))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert urllib.request.urlopen(f"{url}/ok.txt", timeout=5).read() == b"public"
        for path in ("/escape/key.txt", "/escape/"):
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(url + path, timeout=5)
            assert err.value.code == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_facet_page_never_lets_a_catalog_string_close_its_script(tmp_path):
    """Regression: a filename containing `</script>` (legal on Unix) closed the
    data element and ran whatever followed it when the facet page was opened."""
    from navig_explore.vision import catalog
    from navig_explore.vision import gallery as vg

    root = tmp_path / "lib"
    img = _img(root / "a.jpg")
    evil = "</script><img src=x onerror=alert(1)>.jpg"
    conn = catalog.connect(root)
    conn.execute(
        """INSERT INTO files (path, root, rel, name, ext, size, mtime, sha256,
                              present, first_seen)
           VALUES (?,?,?,?,?,?,?,?,1,'now')""",
        (str(img), str(root.resolve()), "a.jpg", evil, ".jpg", 1, 0.0, "e" * 64))
    conn.execute("INSERT INTO assets (sha256, decoded) VALUES (?,1)", ("e" * 64,))
    conn.commit()

    out, stats = vg.write_facets(root, tmp_path / "out" / "index.html", quiet=True)
    assert stats["shown"] == 1
    page = out.read_text(encoding="utf-8")
    assert evil not in page
    assert page.count("</script>") == 2, "only the page's own two scripts may close"
    assert "\u003c/script\u003e" in page
    assert "esc(d.n)" in page


@pytest.mark.parametrize("cap", [0, -1])
def test_a_nonpositive_cap_is_rejected(tree, cap):
    """Regression: -1 sliced images[:-1] and 0 silently disabled the cap."""
    from typer.testing import CliRunner

    from navig_explore.commands.explore import explore_app

    with pytest.raises(ValueError, match="at least 1"):
        gal.build_gallery(tree, max_per_section=cap)
    assert not (tree / "gallery.html").exists()
    res = CliRunner().invoke(explore_app, ["gallery", str(tree), "--max-per-section", str(cap)])
    assert res.exit_code != 0
    assert not (tree / "gallery.html").exists()


def test_the_cap_counts_rendered_tiles_not_undecodable_files(tmp_path):
    """Regression: an undecodable file sorted into the capped slice used up a slot, so a
    cap of 2 rendered ONE tile while valid images further down were never considered."""
    (tmp_path / "set").mkdir()
    (tmp_path / "set" / "a.jpg").write_bytes(b"not a real jpeg")
    _img(tmp_path / "set" / "b.png")
    _img(tmp_path / "set" / "c.png")
    _img(tmp_path / "set" / "d.png")
    stats = gal.build_gallery(tmp_path, max_per_section=2, include_root=False)
    assert stats["images"] == 2
    assert stats["capped"]["set"] == (2, 4)
    html = (tmp_path / "gallery.html").read_text(encoding="utf-8")
    assert "b.png" in html and "c.png" in html and "d.png" not in html


def test_sections_whose_names_slug_alike_get_distinct_ids(tmp_path):
    """Regression: "A B" and "A-B" both became id="a-b", and a folder named "Video" or
    "root" collided with the fixed sections — the page groups filter/lightbox by id."""
    import re

    for name in ("A B", "A-B", "Video", "root"):
        _img(tmp_path / name / "x.png")
    _img(tmp_path / "loose.png")
    (tmp_path / "Video" / "clip.mp4").write_bytes(b"\x00" * 16)
    gal.build_gallery(tmp_path)
    html = (tmp_path / "gallery.html").read_text(encoding="utf-8")
    ids = re.findall(r'<section id="([^"]+)"', html)
    assert len(ids) == 6 and len(set(ids)) == 6, ids
    hrefs = re.findall(r'<nav>.*?</nav>', html, re.S)[0]
    assert sorted(re.findall(r'href="#([^"]+)"', hrefs)) == sorted(ids)


def test_a_video_cap_never_overwrites_an_image_folder_named_video(tmp_path):
    """Regression: capped["Video"] for the videos replaced the cap of an image folder
    labelled "Video", so `dropped` undercounted by that whole section."""
    for i in range(3):
        _img(tmp_path / "Video" / f"{i}.png")
        (tmp_path / "Video" / f"{i}.mp4").write_bytes(b"\x00" * 16)
    stats = gal.build_gallery(tmp_path, max_per_section=1)
    assert stats["capped"]["Video"] == (1, 3)
    assert stats["capped"]["Video (videos)"] == (1, 3)
    assert stats["dropped"] == 4


def test_serve_percent_encodes_the_page_path(tree, tmp_path, monkeypatch, capsys):
    """Regression: a '#' in --out turned the rest of the printed URL into a fragment."""
    out = tree / "my #1 gallery.html"
    gal.build_gallery(tree, out)
    opened = []

    class FakeServer:
        server_address = ("127.0.0.1", 54321)

        def __init__(self, addr, _handler):
            pass

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr("navig.http_bind.ThreadingHTTPServer", FakeServer)
    monkeypatch.setattr("webbrowser.open", opened.append)
    gal.serve_gallery(out, tree, port=54321)
    assert "/my%20%231%20gallery.html" in capsys.readouterr().out
    assert opened and opened[0].endswith("/my%20%231%20gallery.html")


def test_recursive_includes_a_video_only_folder(tmp_path):
    """Regression: emptiness was decided by images alone, so a folder of videos got no
    gallery and no index entry under --recursive."""
    _img(tmp_path / "photos" / "a.png")
    (tmp_path / "clips").mkdir()
    (tmp_path / "clips" / "a.mp4").write_bytes(b"\x00" * 16)
    for year in ("2009", "2010"):
        _img(tmp_path / "big" / year / "a.png")
        _img(tmp_path / "big" / year / "b.png")
    (tmp_path / "big" / "movies").mkdir()
    (tmp_path / "big" / "movies" / "m.mp4").write_bytes(b"\x00" * 16)
    res = gal.build_gallery_tree(tmp_path, split_over=3)
    labels = [lbl for lbl, _ in res["built"]]
    assert "clips" in labels and "big/movies" in labels
    assert (tmp_path / "clips" / "gallery.html").is_file()
    assert 'href="clips/gallery.html"' in Path(res["index"]).read_text(encoding="utf-8")
    assert res["videos"] >= 2


def test_recursive_split_keeps_the_folders_own_loose_files(tmp_path):
    """Regression: expanding an oversized folder into its children dropped the images
    stored directly in it from every gallery and from the total."""
    for i in range(3):
        _img(tmp_path / "big" / f"loose{i}.png")
    (tmp_path / "big" / "loose.mp4").write_bytes(b"\x00" * 16)
    for i in range(2):
        _img(tmp_path / "big" / "2009" / f"{i}.png")
    (tmp_path / "big" / "2009" / "in-year.mp4").write_bytes(b"\x00" * 16)
    res = gal.build_gallery_tree(tmp_path, split_over=4)
    built = dict(res["built"])
    assert built["big (loose files)"] == 3 and built["big/2009"] == 2
    assert res["images"] == 5
    page = (tmp_path / "big" / "gallery.html").read_text(encoding="utf-8")
    assert "loose0.png" in page and "loose.mp4" in page
    assert "2009/0.png" not in page and "in-year.mp4" not in page   # that is 2009's page
    assert res["videos"] == 2                                        # each video once
