"""The wired side of `navig audio publish --upload` — NobiCast's admin contract.

What is pinned: idempotency (find by number/slug, 409 re-find, upsert semantics —
a re-publish must never duplicate an episode row), the SINGLE-audio refusal (the
API's upsert would silently keep only the last file of an album), auth errors
carrying the fix (the cookie, not a bare 401), and the multipart shape the Pages
function actually parses (`file` + `kind`).

No live calls: a scripted client stands in for httpx.
"""

from __future__ import annotations

import json

import pytest

from navig_audio.podcast import publish


class _Resp:
    def __init__(self, payload=None, status=200, text=""):
        self._payload = payload if payload is not None else {}
        self.status_code = status
        self.text = text

    def json(self):
        return self._payload


class _Client:
    """Scripted httpx stand-in: GETs and POSTs answer from queues, all recorded."""

    is_closed = False

    def __init__(self, gets=None, posts=None):
        self.gets = list(gets or [])
        self.posts = list(posts or [])
        self.calls: list[tuple[str, str, dict]] = []

    async def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        if not self.gets:
            raise AssertionError(f"unexpected GET {url}")
        return self.gets.pop(0)

    async def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        if not self.posts:
            raise AssertionError(f"unexpected POST {url}")
        return self.posts.pop(0)

    async def aclose(self):
        self.is_closed = True

    def creates(self) -> list[tuple[str, str, dict]]:
        """POSTs to the episodes COLLECTION (create calls, not the upload)."""
        return [c for c in self.calls
                if c[0] == "POST" and c[1].rstrip("/").endswith("/episodes")]


def _plan(tmp_path, *, tracks=1, langs=("fr",), size=64, episode=7, slug="ouverture"):
    """A rendered episode of `tracks` files in `langs`, as plan_upload reads it."""
    root = tmp_path / "ep007-ouverture"
    languages = {}
    for lang in langs:
        (root / lang).mkdir(parents=True)
        items = []
        for i in range(1, tracks + 1):
            name = f"{i:02d}-part.mp3"
            (root / lang / name).write_bytes(b"a" * size)
            items.append({"number": i, "title": f"Part {i}", "file": name,
                          "duration_s": 10.0, "bytes": size})
        languages[lang] = {"lang": lang, "tracks": items}
    (root / "metadata.json").write_text(
        json.dumps({"episode": episode, "slug": slug, "title": "Ouverture",
                    "languages": languages}),
        encoding="utf-8",
    )
    return publish.plan_upload(root)


async def test_new_episode_is_created_then_uploaded(tmp_path):
    client = _Client(
        gets=[_Resp({"episodes": []}),  # slug search
              _Resp({"episodes": []})],  # number lookup in the unfiltered list
        posts=[_Resp({"ok": True, "episode": {"id": 5}}, status=201),
               _Resp({"ok": True, "asset": {"key": "audio/ep7.mp3"}}, status=201)],
    )
    result = await publish.publish_upload(
        _plan(tmp_path), session="abc", base_url="https://nobicast.com", client=client
    )
    assert result.episode_id == 5 and result.episode_existed is False
    assert result.url == "https://nobicast.com/episodes/ouverture"
    creates = client.creates()
    assert len(creates) == 1
    assert creates[0][2]["json"] == {
        "number": 7, "slug": "ouverture", "title": "Ouverture", "type": "podcast",
    }
    uploads = [c for c in client.calls if c[0] == "POST" and c[1].endswith("/upload")]
    assert len(uploads) == 1
    assert uploads[0][2]["data"] == {"kind": "audio"}
    assert "file" in uploads[0][2]["files"]
    assert uploads[0][2]["headers"]["Cookie"] == "session=abc"
    # the key the SERVER wrote, not the planned multi-track scheme
    assert result.r2_key == "audio/ep7.mp3"


async def test_the_reported_key_falls_back_to_the_server_derived_form(tmp_path):
    client = _Client(
        gets=[_Resp({"episodes": [{"id": 9, "number": 7, "slug": "ouverture"}]})],
        posts=[_Resp({"ok": True}, status=201)],
    )
    result = await publish.publish_upload(_plan(tmp_path), session="x", client=client)
    assert result.r2_key == "audio/ep7.mp3"
    assert result.to_dict()["r2_key"] == "audio/ep7.mp3"


async def test_the_reported_key_comes_from_the_upload_response(tmp_path):
    client = _Client(
        gets=[_Resp({"episodes": [{"id": 9, "number": 7, "slug": "ouverture"}]})],
        posts=[_Resp({"ok": True, "asset": {"r2_key": "audio/ep7-v2.mp3"}}, status=201)],
    )
    result = await publish.publish_upload(_plan(tmp_path), session="x", client=client)
    assert result.r2_key == "audio/ep7-v2.mp3"


async def test_existing_episode_is_reused_not_duplicated(tmp_path):
    client = _Client(
        gets=[_Resp({"episodes": [{"id": 9, "number": 7, "slug": "ouverture"}]})],
        posts=[_Resp({"ok": True}, status=201)],
    )
    result = await publish.publish_upload(_plan(tmp_path), session="x", client=client)
    assert result.episode_id == 9 and result.episode_existed is True
    assert client.creates() == []  # only the upload POSTed


async def test_a_renamed_episode_is_found_by_its_number(tmp_path):
    # The row kept number 7 under an OLD slug: the slug search cannot return it,
    # so the number lookup must — creating would only 409.
    client = _Client(
        gets=[_Resp({"episodes": []}),
              _Resp({"episodes": [{"id": 3, "number": 7, "slug": "old"}]})],
        posts=[_Resp({"ok": True}, status=201)],
    )
    result = await publish.publish_upload(
        _plan(tmp_path, slug="new"), session="x", client=client
    )
    assert result.episode_id == 3 and result.episode_existed is True
    assert client.creates() == []
    assert client.calls[1][2]["params"] == {"limit": 100}


async def test_a_409_race_falls_back_to_refinding_the_row(tmp_path):
    client = _Client(
        gets=[_Resp({"episodes": []}),  # first find: nothing by slug
              _Resp({"episodes": []}),  # ... nor by number
              _Resp({"episodes": [{"id": 12, "number": 7, "slug": "ouverture"}]})],
        posts=[_Resp({"ok": False,
                      "error": "Episode with this number or slug already exists"},
                     status=409),
               _Resp({"ok": True}, status=201)],
    )
    result = await publish.publish_upload(_plan(tmp_path), session="x", client=client)
    assert result.episode_id == 12 and result.episode_existed is True


async def test_an_album_is_refused_with_the_schema_blockers(tmp_path):
    plan = _plan(tmp_path, tracks=2, langs=("fr", "en"))
    client = _Client()
    with pytest.raises(publish.PublishError, match="ONE audio file"):
        await publish.publish_upload(plan, session="x", client=client)
    # the refusal happens BEFORE any network call — an album must never half-upload
    assert client.calls == []
    assert any("episode_tracks" in b for b in publish.blockers())


async def test_a_missing_session_says_how_to_fix_it(tmp_path):
    client = _Client(
        gets=[_Resp({"error": "Unauthorized", "message": "Authentication required"},
                    status=401)],
    )
    with pytest.raises(publish.PublishError, match="session"):
        await publish.publish_upload(_plan(tmp_path), session="stale", client=client)


async def test_a_missing_episode_number_is_refused_before_any_call(tmp_path):
    plan = _plan(tmp_path)
    plan.episode = None  # metadata without `episode:` — refused, not guessed
    client = _Client()
    with pytest.raises(publish.PublishError, match="episode:"):
        await publish.publish_upload(plan, session="x", client=client)
    assert client.calls == []


async def test_an_oversized_file_is_refused_before_any_call(tmp_path):
    plan = _plan(tmp_path, size=publish.MAX_UPLOAD_BYTES + 1)
    client = _Client()
    with pytest.raises(publish.PublishError, match="50 MB"):
        await publish.publish_upload(plan, session="x", client=client)
    assert client.calls == []


async def test_an_unknown_episode_type_is_refused(tmp_path):
    client = _Client()
    with pytest.raises(publish.PublishError, match="unknown episode type"):
        await publish.publish_upload(
            _plan(tmp_path), session="x", episode_type="vlog", client=client
        )
    assert client.calls == []


def test_session_cookie_normalization():
    assert publish.normalize_session_cookie("abc123") == "session=abc123"
    assert publish.normalize_session_cookie("session=abc123") == "session=abc123"
    header = "a=b; session=abc123"
    assert publish.normalize_session_cookie(header) == header
    with pytest.raises(publish.PublishError):
        publish.normalize_session_cookie("   ")


# ── the CLI surface ───────────────────────────────────────────────────────────


def _episode_dir(tmp_path):
    root = tmp_path / "ep007-ouverture"
    (root / "fr").mkdir(parents=True)
    (root / "fr" / "01-part.mp3").write_bytes(b"a" * 10)
    (root / "metadata.json").write_text(
        json.dumps({"episode": 7, "slug": "ouverture", "title": "O",
                    "languages": {"fr": {"lang": "fr", "tracks": [
                        {"number": 1, "title": "P", "file": "01-part.mp3",
                         "duration_s": 1.0, "bytes": 10}]}}}),
        encoding="utf-8",
    )
    return root


def test_publish_without_upload_still_only_plans(tmp_path):
    from typer.testing import CliRunner

    from navig_audio.commands.audio import audio_app

    res = CliRunner().invoke(audio_app, ["publish", str(_episode_dir(tmp_path))])
    assert res.exit_code == 0, res.output
    # the plan path must NOT require a session
    assert "audio/ep7/fr/01-part.mp3" in res.output
    assert "--upload" in res.output


def test_upload_without_a_session_is_a_usage_error(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from navig_audio.commands.audio import audio_app
    from navig_vault.core import get_vault

    monkeypatch.delenv("NOBICAST_SESSION", raising=False)
    vault = get_vault()
    monkeypatch.setattr(vault, "get_api_key", lambda *a, **k: None)
    monkeypatch.setattr(vault, "get_secret", lambda *a, **k: None)

    res = CliRunner().invoke(audio_app, ["publish", str(_episode_dir(tmp_path)),
                                         "--upload"])
    assert res.exit_code == 2, res.output
    assert "session" in res.output.lower()


def test_a_vaulted_session_is_revealed_not_redacted(monkeypatch):
    # get_secret returns a redacting SecretStr: str() of it is "***", which would
    # be sent as `session=***` and fail auth every time.
    from navig_vault.core import get_vault
    from navig_vault.secret_str import SecretStr

    from navig_audio.commands.episode import _nobicast_session

    monkeypatch.delenv("NOBICAST_SESSION", raising=False)
    vault = get_vault()
    monkeypatch.setattr(vault, "get_api_key", lambda *a, **k: None)
    monkeypatch.setattr(vault, "get_secret", lambda *a, **k: SecretStr("abc"))

    assert _nobicast_session() == "abc"
