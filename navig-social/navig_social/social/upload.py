"""Upload a video file to YouTube — the piece `fan-out` never had.

`fan-out` publishes a TEXT brief. A finished vertical video needed a
different verb, and the OAuth connection already carried the
``youtube.force-ssl`` scope (it covers upload), so the capability was there and only the
command was missing.

Design notes:
  * **Resumable upload.** A 12 MB reel over a flaky line should not start
    again from zero, and YouTube's resumable endpoint is the documented
    path for anything that is not trivially small.
  * **The access token is refreshed before use, not after a failure.**
    Google's tokens last an hour; a weekly scheduled job will ALWAYS find
    an expired one, so refreshing lazily-on-401 would mean every run
    burns a failed request first.
  * **No refresh token is a hard, named error.** Without it a scheduled
    upload cannot work at all, and the fix is one command. Saying so is
    more useful than a 401 traceback.
  * Nothing here decides *whether* to publish. The caller does.
"""
from __future__ import annotations

import http.client
import json
import mimetypes
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .credentials import get_token
from .oauth import SocialOAuthError, refresh_provider

UPLOAD_URL = ("https://www.googleapis.com/upload/youtube/v3/videos"
              "?uploadType=resumable&part=snippet,status")
CHUNK = 1024 * 1024 * 4          # 4 MiB — YouTube wants a multiple of 256 KiB
MAX_TITLE = 100
MAX_DESC = 5000


class UploadError(RuntimeError):
    pass


@dataclass
class Uploaded:
    video_id: str
    url: str
    title: str
    privacy: str
    bytes_sent: int


# ── auth ──────────────────────────────────────────────────────────────────

def refresh_access_token(account: str | None = None) -> str:
    """Renew and return one connected channel's access token.

    OAuth's account-aware refresh path owns the vault labels.  Keeping the upload
    path on that same primitive prevents a secondary channel from accidentally
    reading or overwriting the default channel's refresh token.
    """
    try:
        refresh_provider("youtube", account)
    except SocialOAuthError as exc:
        selected = f" for channel {account}" if account else ""
        raise UploadError(
            f"could not refresh the YouTube connection{selected}: {exc}\n"
            "  Reconnect it with: navig social connect youtube"
        ) from exc
    access = get_token("youtube", account)
    if not access:
        raise UploadError(f"YouTube channel {account or 'default'} has no stored access token")
    return access


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def channel_of(token: str) -> dict | None:
    req = urllib.request.Request(
        "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true",
        headers=_auth_header(token))
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            items = json.loads(r.read().decode()).get("items") or []
        if not items:
            return None
        s = items[0]["snippet"]
        return {"id": items[0]["id"], "title": s.get("title"),
                "handle": s.get("customUrl")}
    except Exception:
        return None


# Transport failures a long upload over a flaky line can hit.  HTTPError is a
# subclass of OSError, so every caller catches it first.
_TRANSPORT_ERRORS = (OSError, http.client.HTTPException)
MAX_RESUMES = 5


def _send(req: urllib.request.Request, *, timeout: float) -> tuple[dict | None, int | None]:
    """PUT to the resumable session: ``(video, None)`` when done, else ``(None, acked)``.

    ``acked`` is the next byte the server wants (from a 308's ``Range``; ``0``
    when a 308 carries none).  ``None`` for both means a 2xx without a video,
    which the caller treats as "chunk accepted".  Other HTTP errors and
    transport errors propagate.
    """
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = r.read().decode()
            if r.status in (200, 201):
                return json.loads(payload), None
            return None, None
    except urllib.error.HTTPError as e:
        # 308 = "keep going", which urllib raises rather than returns
        if e.code == 308:
            rng = e.headers.get("Range")
            return None, (int(rng.split("-")[1]) + 1 if rng else 0)
        raise


def _query_offset(session: str, size: int) -> tuple[dict | None, int | None]:
    """Ask the session how many bytes it holds (``Content-Range: bytes */size``).

    A transport failure here returns ``(None, None)`` — the caller retries from
    its current offset, still within its resume budget.
    """
    req = urllib.request.Request(
        session, data=b"", method="PUT",
        headers={"Content-Length": "0", "Content-Range": f"bytes */{size}"})
    try:
        return _send(req, timeout=60)
    except urllib.error.HTTPError as e:
        raise UploadError(f"could not resume the upload ({e.code}): "
                          f"{e.read().decode()[:400]}") from e
    except _TRANSPORT_ERRORS:
        return None, None


# ── upload ────────────────────────────────────────────────────────────────

def upload(
    path: str | Path,
    *,
    title: str,
    description: str = "",
    tags: list[str] | None = None,
    privacy: str = "private",
    category_id: str = "22",
    made_for_kids: bool = False,
    shorts: bool = True,
    account: str | None = None,
    on_progress=None,
) -> Uploaded:
    """Upload *path* and return the created video.

    `privacy` defaults to **private** on purpose: an automated job should
    never make something public without the caller saying so out loud.
    """
    p = Path(path)
    if not p.is_file():
        raise UploadError(f"no such file: {p}")
    size = p.stat().st_size
    if size == 0:
        raise UploadError(f"file is empty: {p}")
    if privacy not in {"private", "unlisted", "public"}:
        raise UploadError(f"privacy must be private, unlisted or public — got {privacy!r}")

    title = (title or p.stem).strip()[:MAX_TITLE]
    desc = (description or "").strip()
    if shorts and "#shorts" not in (title + desc).lower():
        # YouTube keys Shorts off the aspect and length, but the tag is what
        # makes it surface reliably in the Shorts shelf.
        desc = (desc + "\n\n#Shorts").strip()
    desc = desc[:MAX_DESC]

    token = refresh_access_token(account)
    # Verify the refreshed credential immediately before opening an upload
    # session.  A mismatched token must never put a video on another channel.
    from .accounts import default_id

    expected_channel = account or default_id("youtube")
    if not expected_channel:
        raise UploadError(
            "the default YouTube connection predates channel identity tracking; "
            "reconnect it with `navig social connect youtube` before uploading"
        )
    actual_channel = channel_of(token)
    if actual_channel is None:
        raise UploadError("could not verify which YouTube channel the selected token controls")
    if actual_channel["id"] != expected_channel:
        raise UploadError(
            "YouTube credential/channel mismatch: "
            f"requested {expected_channel}, Google returned {actual_channel['id']} "
            f"({actual_channel.get('title') or 'unnamed'}). Reconnect that channel."
        )

    meta = {
        "snippet": {"title": title, "description": desc,
                    "tags": (tags or [])[:30], "categoryId": category_id},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": made_for_kids},
    }
    ctype = mimetypes.guess_type(p.name)[0] or "video/mp4"

    # 1 · open a resumable session
    req = urllib.request.Request(
        UPLOAD_URL, data=json.dumps(meta).encode(),
        headers={**_auth_header(token),
                 "Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Length": str(size),
                 "X-Upload-Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            session = r.headers.get("Location")
    except urllib.error.HTTPError as e:
        raise UploadError(f"could not start the upload ({e.code}): "
                          f"{e.read().decode()[:400]}") from e
    except _TRANSPORT_ERRORS as e:
        raise UploadError(f"could not start the upload: {e}") from e
    if not session:
        raise UploadError("YouTube did not return a resumable session URL")

    # 2 · send it, one chunk at a time.  A transport failure (DNS, reset,
    # timeout) asks the session how far it got and resumes from there, a
    # bounded number of times, instead of escaping with the session URL lost.
    sent = 0
    failures = 0
    with p.open("rb") as fh:
        while sent < size:
            fh.seek(sent)
            chunk = fh.read(CHUNK)
            if not chunk:
                break
            last = sent + len(chunk) - 1
            put = urllib.request.Request(
                session, data=chunk, method="PUT",
                headers={"Content-Length": str(len(chunk)),
                         "Content-Range": f"bytes {sent}-{last}/{size}",
                         "Content-Type": ctype})
            try:
                video, acked = _send(put, timeout=300)
            except urllib.error.HTTPError as e:
                raise UploadError(f"upload failed at byte {sent} ({e.code}): "
                                  f"{e.read().decode()[:400]}") from e
            except _TRANSPORT_ERRORS as e:
                failures += 1
                if failures > MAX_RESUMES:
                    raise UploadError(
                        f"upload interrupted at byte {sent} after {MAX_RESUMES} "
                        f"resume attempts: {e}") from e
                video, acked = _query_offset(session, size)
                if video is None:
                    if acked is not None:
                        sent = acked
                    continue
            else:
                failures = 0
            if video is not None:
                vid = video.get("id")
                return Uploaded(vid, f"https://youtu.be/{vid}", title, privacy, size)
            # A 308 reports what the server persisted; a 308 with no Range
            # persisted nothing, so the offset is 0, never "the chunk we sent".
            sent = acked if acked is not None else sent + len(chunk)
            if on_progress:
                on_progress(sent, size)
    raise UploadError("the upload finished sending but YouTube returned no video id")
