"""Publishing to NobiCast — the contract, and what has to change before it can run.

This module deliberately does **not** upload anything yet. It reads and validates the
``metadata.json`` a render produces, so the contract is fixed and testable now, and the
upload becomes a small addition later rather than a redesign.

The hold-up is on the NobiCast side, and it is structural rather than cosmetic. As it
stands the app can store exactly one audio file per episode:

* ``episode_assets`` has primary key ``(episode_id, kind)``, so one ``audio`` row per
  episode — an album of tracks has nowhere to go.
* the R2 key is derived as ``audio/ep{number}.{ext}``, so a second track or a second
  language would overwrite the first.
* there is no ``lang`` column anywhere, and the web app is hardcoded French.
* there is no ``duration`` column; the RSS feed emits ``0:00:00`` for every episode.

What it needs is an ``episode_tracks`` table keyed by ``(episode_id, lang, track_no)``
and a key scheme like ``audio/ep{number}/{lang}/{NN}-{slug}.mp3``. Until that exists,
:func:`plan_upload` reports exactly what would be sent so the shape can be reviewed
before anything is written to a live bucket.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# The key scheme the NobiCast side will need, once it can hold more than one file.
R2_KEY_TEMPLATE = "audio/ep{number}/{lang}/{stem}.mp3"

# nobicast-web caps uploads at 50 MB per audio file.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


class PublishError(RuntimeError):
    """The rendered episode cannot be published as it stands."""


@dataclass
class PlannedUpload:
    lang: str
    track_no: int
    title: str
    local: Path
    r2_key: str
    duration_s: float
    bytes: int

    @property
    def too_large(self) -> bool:
        return self.bytes > MAX_UPLOAD_BYTES

    def to_dict(self) -> dict[str, Any]:
        return {
            "lang": self.lang,
            "track_no": self.track_no,
            "title": self.title,
            "local": str(self.local),
            "r2_key": self.r2_key,
            "duration_s": round(self.duration_s, 3),
            "bytes": self.bytes,
            "too_large": self.too_large,
        }


@dataclass
class UploadPlan:
    episode: int | None
    slug: str
    title: str
    uploads: list[PlannedUpload] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def languages(self) -> list[str]:
        return sorted({u.lang for u in self.uploads})

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode": self.episode,
            "slug": self.slug,
            "title": self.title,
            "languages": self.languages,
            "uploads": [u.to_dict() for u in self.uploads],
            "warnings": self.warnings,
        }


def load_metadata(episode_dir: Path) -> dict[str, Any]:
    """Read the metadata contract written by a render."""
    path = Path(episode_dir) / "metadata.json"
    if not path.exists():
        raise PublishError(
            f"no metadata.json in {episode_dir} — render the episode first "
            f"(`navig audio render <scenario.md>`)"
        )
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PublishError(f"metadata.json is not valid JSON: {exc}") from exc


def plan_upload(episode_dir: Path, *, languages: list[str] | None = None) -> UploadPlan:
    """Work out exactly what would be uploaded, without uploading it."""
    episode_dir = Path(episode_dir)
    meta = load_metadata(episode_dir)

    number = meta.get("episode")
    plan = UploadPlan(
        episode=int(number) if number is not None else None,
        slug=str(meta.get("slug") or ""),
        title=str(meta.get("title") or ""),
    )
    if plan.episode is None:
        plan.warnings.append(
            "the scenario has no `episode:` number, and the R2 key scheme is built from "
            "it — add one to the frontmatter before publishing"
        )

    wanted = {lang.lower() for lang in languages} if languages else None
    for lang, payload in (meta.get("languages") or {}).items():
        if wanted and lang.lower() not in wanted:
            continue
        for track in payload.get("tracks", []):
            local = episode_dir / lang / str(track.get("file") or "")
            if not local.exists():
                plan.warnings.append(f"missing rendered file: {local}")
                continue
            upload = PlannedUpload(
                lang=lang,
                track_no=int(track.get("number") or 0),
                title=str(track.get("title") or ""),
                local=local,
                r2_key=R2_KEY_TEMPLATE.format(
                    number=plan.episode if plan.episode is not None else "x",
                    lang=lang,
                    stem=local.stem,
                ),
                duration_s=float(track.get("duration_s") or 0.0),
                bytes=int(track.get("bytes") or local.stat().st_size),
            )
            if upload.too_large:
                plan.warnings.append(
                    f"{local.name} is {upload.bytes / 1_048_576:.1f} MB, over the "
                    f"50 MB upload limit"
                )
            plan.uploads.append(upload)

    if not plan.uploads:
        raise PublishError(
            "nothing to publish — no rendered tracks found in "
            f"{episode_dir} for {', '.join(sorted(wanted)) if wanted else 'any language'}"
        )
    plan.uploads.sort(key=lambda u: (u.lang, u.track_no))
    return plan


def blockers() -> list[str]:
    """What NobiCast needs before an upload can actually happen."""
    return [
        "episode_assets has PK (episode_id, kind) — one audio row per episode; an album "
        "needs an episode_tracks table keyed (episode_id, lang, track_no)",
        "R2 keys are derived as audio/ep{number}.{ext} and would collide across tracks "
        "and languages; needs " + R2_KEY_TEMPLATE,
        "no lang column on episodes, and the web app is hardcoded French",
        "no duration column; the RSS feed hardcodes <itunes:duration>0:00:00",
    ]


# ── The upload itself (single-audio schema; albums wait for the blockers) ─────

DEFAULT_BASE_URL = "https://nobicast.com"

# The admin API's own words — used verbatim in errors so the fix is obvious.
_AUTH_HINT = (
    "copy the `session` cookie from a logged-in nobicast.com admin browser "
    "(DevTools → Application → Cookies), then `navig vault set nobicast <value>` "
    "or export NOBICAST_SESSION=<value>"
)


@dataclass
class PublishResult:
    """One published episode: which row was used, what landed, where to see it."""

    episode_id: int
    number: int
    slug: str
    r2_key: str
    bytes: int
    episode_existed: bool
    base_url: str

    @property
    def url(self) -> str:
        return f"{self.base_url.rstrip('/')}/episodes/{self.slug}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "number": self.number,
            "slug": self.slug,
            "r2_key": self.r2_key,
            "bytes": self.bytes,
            "episode_existed": self.episode_existed,
            "url": self.url,
        }


def normalize_session_cookie(raw: str) -> str:
    """Accept a bare session id or a pasted cookie; return a Cookie header value.

    People paste either form — a value copied from the Cookies panel, or a whole
    `session=…` / `a=b; session=…` header — and rejecting the second would waste
    a roundtrip teaching a format the browser already produced.
    """
    value = raw.strip()
    if not value:
        raise PublishError("empty NobiCast session")
    if "session=" in value:
        return value
    return f"session={value}"


def _api_error(resp: Any, what: str) -> PublishError:
    """Raise with NobiCast's OWN message (401/403/409 all say what to do)."""
    try:
        payload = resp.json()
        detail = payload.get("message") or payload.get("error") or payload
    except Exception:  # noqa: BLE001 — a non-JSON body is still worth reporting
        detail = (getattr(resp, "text", "") or "").strip()[:300] or "no detail"
    status = getattr(resp, "status_code", 0)
    if status in (401, 403):
        return PublishError(f"{what}: {detail} — {_AUTH_HINT}")
    return PublishError(f"{what} failed ({status}): {detail}")


async def _find_episode(client: Any, base: str, headers: dict[str, str],
                        *, number: int, slug: str) -> int | None:
    """The existing episode with this number or slug, or None.

    The admin API creates nothing on collision (409), and its search matches
    text — so the id is found by fetching a page and filtering locally rather
    than trusting a search hit to be the right row. A slug search cannot return
    a row that kept its number under an OLD slug, so when it finds no number
    match the unfiltered listing is checked for the number too.
    """

    async def _list(params: dict[str, Any]) -> list[dict[str, Any]]:
        resp = await client.get(
            f"{base}/api/admin/episodes", params=params, headers=headers,
        )
        if resp.status_code >= 400:
            raise _api_error(resp, "listing episodes")
        return (resp.json() or {}).get("episodes") or []

    episodes = await _list({"search": slug, "limit": 100})
    by_slug = next((ep for ep in episodes if ep.get("slug") == slug), None)
    by_number = next((ep for ep in episodes if ep.get("number") == number), None)
    if by_number is None:
        by_number = next(
            (ep for ep in await _list({"limit": 100}) if ep.get("number") == number),
            None,
        )
    if by_slug is not None and by_number is not None and by_slug["id"] != by_number["id"]:
        # Two different rows claim this episode: uploading would overwrite one
        # of them while the other stays — refuse instead of guessing.
        raise PublishError(
            f"episode number {number} belongs to row {by_number['id']} but slug "
            f"{slug!r} belongs to row {by_slug['id']} — fix the scenario's "
            "`episode:` number or slug so both name the same episode"
        )
    match = by_slug or by_number
    return int(match["id"]) if match is not None else None


def _stored_key(resp: Any, *, number: int, local: Path) -> str:
    """The R2 key the server actually wrote, not the planned future scheme.

    The upload response names its asset key; when it does not, report the key the
    current single-audio endpoint derives (``audio/ep{number}.{ext}``).
    """
    try:
        payload = resp.json() or {}
    except Exception:  # noqa: BLE001 — a non-JSON success body still uploaded
        payload = {}
    asset = payload.get("asset") if isinstance(payload, dict) else None
    if isinstance(asset, dict):
        key = asset.get("r2_key") or asset.get("key")
        if key:
            return str(key)
    ext = local.suffix.lstrip(".").lower() or "mp3"
    return f"audio/ep{number}.{ext}"


async def publish_upload(
    plan: UploadPlan,
    *,
    base_url: str = DEFAULT_BASE_URL,
    session: str,
    episode_type: str = "podcast",
    client: Any | None = None,
) -> PublishResult:
    """Create (or reuse) the episode row and upload its ONE audio file.

    The single-audio schema is enforced HERE, not at the API: NobiCast's
    ``episode_assets`` upsert would silently REPLACE the audio of a second track
    or second language, so an album upload would look successful while losing
    everything but the last file. Multi-track renders are refused with the
    blockers the schema change still needs.

    Idempotent by design: re-running finds the episode by number/slug and the
    upload endpoint upserts ``kind='audio'`` — a re-publish replaces the audio,
    it never duplicates a row.
    """
    if plan.episode is None:
        raise PublishError(
            "the scenario has no `episode:` number — add it to the frontmatter, "
            "the episode row is keyed by it"
        )
    if episode_type not in ("podcast", "preparation", "live", "replay", "special"):
        raise PublishError(
            f"unknown episode type {episode_type!r} — "
            "podcast | preparation | live | replay | special"
        )
    if len(plan.uploads) > 1:
        raise PublishError(
            f"this render has {len(plan.uploads)} tracks "
            f"({', '.join(plan.languages)}); NobiCast stores ONE audio file per "
            "episode, so publishing would keep only the last upload:\n"
            + "\n".join(f"• {b}" for b in blockers())
        )
    upload = plan.uploads[0]
    if upload.too_large:
        raise PublishError(
            f"{upload.local.name} is {upload.bytes / 1_048_1024:.1f} MB — "
            "nobicast-web rejects audio over 50 MB"
        )

    import httpx

    base = base_url.rstrip("/")
    headers = {"Cookie": normalize_session_cookie(session)}
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=120.0)
    try:
        episode_id = await _find_episode(
            client, base, headers, number=plan.episode, slug=plan.slug
        )
        existed = episode_id is not None
        if episode_id is None:
            resp = await client.post(
                f"{base}/api/admin/episodes",
                headers=headers,
                json={
                    "number": plan.episode,
                    "slug": plan.slug,
                    "title": plan.title or None,
                    "type": episode_type,
                },
            )
            if resp.status_code == 409:
                # Created by a racing run (or a search miss) — re-find it.
                episode_id = await _find_episode(
                    client, base, headers, number=plan.episode, slug=plan.slug
                )
                if episode_id is None:
                    raise _api_error(resp, "creating the episode")
                existed = True
            elif resp.status_code >= 400:
                raise _api_error(resp, "creating the episode")
            else:
                payload = resp.json() or {}
                ep = payload.get("episode") or payload
                episode_id = int(ep.get("id") or 0) or None
                if episode_id is None:
                    raise PublishError(
                        "episode created but the response carried no id — "
                        f"check {base}/episodes/{plan.slug}"
                    )

        # The server derives its stored mime from ITS extension check, but the
        # multipart part must still carry the right type for a .wav/.ogg master.
        import mimetypes

        mime = mimetypes.guess_type(upload.local.name)[0] or "audio/mpeg"
        resp = await client.post(
            f"{base}/api/admin/episodes/{episode_id}/upload",
            headers=headers,
            data={"kind": "audio"},
            files={
                "file": (
                    upload.local.name,
                    upload.local.read_bytes(),
                    mime,
                )
            },
        )
        if resp.status_code >= 400:
            raise _api_error(resp, "uploading the audio")
        stored_key = _stored_key(resp, number=plan.episode, local=upload.local)
    finally:
        if owns_client:
            await client.aclose()

    return PublishResult(
        episode_id=int(episode_id),
        number=plan.episode,
        slug=plan.slug,
        r2_key=stored_key,
        bytes=upload.bytes,
        episode_existed=bool(existed),
        base_url=base,
    )
