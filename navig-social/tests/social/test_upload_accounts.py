"""A YouTube upload stays bound to the explicitly selected connected channel."""
from __future__ import annotations

import pytest
from typer.testing import CliRunner

from navig_social.social import upload


def test_refresh_uses_the_selected_accounts_refresh_slot(monkeypatch):
    seen = []
    monkeypatch.setattr(upload, "refresh_provider", lambda provider, account=None: seen.append((provider, account)))
    monkeypatch.setattr(upload, "get_token", lambda provider, account=None: "second-token")

    assert upload.refresh_access_token("UC2") == "second-token"
    assert seen == [("youtube", "UC2")]


def test_refresh_failure_names_the_selected_channel(monkeypatch):
    def fail(provider, account=None):
        raise upload.SocialOAuthError("invalid_grant")

    monkeypatch.setattr(upload, "refresh_provider", fail)
    with pytest.raises(upload.UploadError, match="channel UC2"):
        upload.refresh_access_token("UC2")


def test_upload_refuses_a_token_for_a_different_channel(monkeypatch, tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    monkeypatch.setattr(upload, "refresh_access_token", lambda account=None: "token")
    monkeypatch.setattr(
        upload, "channel_of", lambda token: {"id": "UC-WRONG", "title": "Wrong channel"}
    )

    with pytest.raises(upload.UploadError, match="credential/channel mismatch"):
        upload.upload(video, title="Clip", account="UC2")


def test_upload_fails_closed_when_google_cannot_identify_the_channel(monkeypatch, tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    monkeypatch.setattr(upload, "refresh_access_token", lambda account=None: "token")
    monkeypatch.setattr(upload, "channel_of", lambda token: None)

    with pytest.raises(upload.UploadError, match="could not verify"):
        upload.upload(video, title="Clip", account="UC2")


def test_upload_rejects_a_legacy_default_without_a_recorded_channel_id(monkeypatch, tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    monkeypatch.setattr(upload, "refresh_access_token", lambda account=None: "token")
    monkeypatch.setattr("navig_social.social.accounts.default_id", lambda provider: "")

    with pytest.raises(upload.UploadError, match="predates channel identity tracking"):
        upload.upload(video, title="Clip")


def test_cli_resolves_and_reports_the_selected_account_in_a_dry_run(monkeypatch, tmp_path):
    from navig_social.commands.social import social_app

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    monkeypatch.setattr(
        "navig_social.social.accounts.resolve_account",
        lambda provider, selector: "UC2" if (provider, selector) == ("youtube", "Personal") else None,
    )

    result = CliRunner().invoke(
        social_app, ["upload", str(video), "--account", "Personal", "--dry-run", "--json"]
    )

    assert result.exit_code == 0, result.output
    assert '"account": "UC2"' in result.output


def test_cli_json_upload_emits_one_json_document_without_progress(monkeypatch, tmp_path):
    """--json must not interleave human progress lines before the JSON document."""
    import json

    from navig_social.commands.social import social_app

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")
    monkeypatch.setattr("navig_social.social.accounts.resolve_account", lambda provider, selector: "UC2")

    def fake_upload(path, *, on_progress=None, **kwargs):
        if on_progress:
            on_progress(5, 5)
        return upload.Uploaded("vid1", "https://youtu.be/vid1", "Clip", "private", 5)

    monkeypatch.setattr(upload, "upload", fake_upload)

    result = CliRunner().invoke(social_app, ["upload", str(video), "--title", "Clip", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["video_id"] == "vid1"


# ── resumable transfer ───────────────────────────────────────────────────

class _Resp:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _incomplete(rng=None):
    import email.message
    import io
    import urllib.error

    hdrs = email.message.Message()
    if rng:
        hdrs["Range"] = rng
    return urllib.error.HTTPError("https://session", 308, "Resume Incomplete", hdrs, io.BytesIO(b""))


def _prepare(monkeypatch, tmp_path, script):
    """Run upload() against a scripted urlopen; return the Content-Range of every session PUT."""
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"0123456789")
    monkeypatch.setattr(upload, "CHUNK", 4)
    monkeypatch.setattr(upload, "refresh_access_token", lambda account=None: "token")
    monkeypatch.setattr(upload, "channel_of", lambda token: {"id": "UC2"})
    ranges = []

    def fake_urlopen(req, timeout=None):
        if req.get_method() == "POST":
            return _Resp(headers={"Location": "https://session"})
        ranges.append(req.headers["Content-range"])
        step = script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    monkeypatch.setattr(upload.urllib.request, "urlopen", fake_urlopen)
    return video, ranges


def test_upload_resumes_from_the_acknowledged_offset_after_a_transport_error(monkeypatch, tmp_path):
    import urllib.error

    done = _Resp(200, b'{"id": "vid1"}')
    script = [
        _incomplete("bytes=0-3"),                 # chunk 1 accepted
        urllib.error.URLError("connection reset"),  # chunk 2 lost in transit
        _incomplete("bytes=0-5"),                 # status query: server holds 6 bytes
        done,                                     # resume from byte 6
    ]
    video, ranges = _prepare(monkeypatch, tmp_path, script)

    result = upload.upload(video, title="Clip", account="UC2")

    assert result.video_id == "vid1"
    assert ranges == ["bytes 0-3/10", "bytes 4-7/10", "bytes */10", "bytes 6-9/10"]


def test_a_persistent_transport_error_is_a_controlled_upload_error(monkeypatch, tmp_path):
    script = [TimeoutError("timed out")] * 50
    video, _ranges = _prepare(monkeypatch, tmp_path, script)

    with pytest.raises(upload.UploadError, match="interrupted at byte 0"):
        upload.upload(video, title="Clip", account="UC2")


def test_a_session_open_transport_error_is_a_controlled_upload_error(monkeypatch, tmp_path):
    import urllib.error

    video, _ranges = _prepare(monkeypatch, tmp_path, [])

    def fail(req, timeout=None):
        raise urllib.error.URLError("dns failure")

    monkeypatch.setattr(upload.urllib.request, "urlopen", fail)
    with pytest.raises(upload.UploadError, match="could not start the upload"):
        upload.upload(video, title="Clip", account="UC2")


def test_a_308_without_range_keeps_the_offset_at_what_the_server_holds(monkeypatch, tmp_path):
    script = [_incomplete(None), _Resp(200, b'{"id": "vid1"}')]
    video, ranges = _prepare(monkeypatch, tmp_path, script)

    upload.upload(video, title="Clip", account="UC2")

    # No Range = nothing persisted: the next PUT restarts at byte 0, not byte 4.
    assert ranges == ["bytes 0-3/10", "bytes 0-3/10"]


def test_upload_to_instagram_dry_run_shows_the_reel_container(tmp_path, monkeypatch):
    import json as _json

    from typer.testing import CliRunner

    from navig_social.commands.social import social_app
    from navig_social.social import accounts as _acc

    monkeypatch.setattr(_acc, "resolve_account", lambda network, account: account or None)
    clip = tmp_path / "desk.fr.reels.mp4"
    clip.write_bytes(b"\x00" * 10)
    r = CliRunner().invoke(social_app, ["upload", str(clip), "--to", "instagram", "-d", "Le masque.",
                                        "--dry-run", "--json"])
    assert r.exit_code == 0, r.output
    got = _json.loads(r.output)
    assert got["surface"] == "reel" and got["container"]["media_type"] == "REELS"
    assert got["container"]["upload_type"] == "resumable" and got["container"]["caption"] == "Le masque."
    bad = CliRunner().invoke(social_app, ["upload", str(clip), "--to", "tiktok"])
    assert bad.exit_code == 2
    story = CliRunner().invoke(social_app, ["upload", str(clip), "--to", "instagram", "--surface", "story",
                                            "--dry-run", "--json"])
    assert _json.loads(story.output)["container"] == {"media_type": "STORIES", "upload_type": "resumable"}
