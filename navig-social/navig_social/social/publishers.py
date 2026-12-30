"""Concrete social publishers.

Each ships with credential wiring keyed by the deck's ``vaultProvider`` name.
Where a single token suffices (X, Facebook Page, LinkedIn, Reddit) the publish
call hits the documented API endpoint; the OAuth/app-setup-heavy bits and
platform API limits are surfaced as clear errors rather than silent failures.

All network calls are best-effort and defensive — failures become a
``PublishReceipt`` with an ``error`` rather than raising.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from navig_social.social.base import BasePublisher
from navig_social.social.credentials import get_config
from navig_social.social.types import PublishReceipt, PublishTarget, RenderedPost

logger = logging.getLogger(__name__)


class TwitterPublisher(BasePublisher):
    name = "twitter"
    char_limit = 280
    # Tweet media needs the separate v1.1 media/upload flow (OAuth 1.0a), which
    # isn't implemented here — so DON'T advertise media support. Advertising it
    # let the composer attach an image that publish() then silently dropped
    # (it only ever sends {"text": …}), reporting a text-only "success". Matches
    # the other text-only publishers (LinkedIn / Facebook / Telegram).
    supports_media = False

    async def publish(self, target: str, post: RenderedPost) -> PublishReceipt:
        if (r := self._require_auth(target)) is not None:
            return r
        try:
            session = await self._session()
            try:
                headers = {"Authorization": f"Bearer {self.token()}", "Content-Type": "application/json"}
                async with session.post(
                    "https://api.twitter.com/2/tweets", json={"text": post.text[:280]}, headers=headers
                ) as resp:
                    data = await resp.json()
                    tid = (data.get("data") or {}).get("id")
                    # Require the tweet id, not just a 2xx: a degraded 200/201 with
                    # no data.id is NOT a confirmed tweet — report it as a failure
                    # rather than a phantom success (parity with facebook/instagram/
                    # threads/pinterest, which all require the returned id).
                    if resp.status in (200, 201) and tid:
                        return PublishReceipt.success(self.name, target, id=tid,
                                                      url=f"https://x.com/i/web/status/{tid}")
                    return PublishReceipt.failure(self.name, target, _api_err(data))
            finally:
                await session.close()
        except Exception as exc:  # noqa: BLE001
            return PublishReceipt.failure(self.name, target, str(exc))

    async def fetch_metrics(self, post_id: str) -> dict[str, int] | None:
        """Tweet public_metrics → views/likes/reposts/replies (absolute counts)."""
        if not self.is_configured() or not post_id:
            return None
        try:
            session = await self._session()
            try:
                headers = {"Authorization": f"Bearer {self.token()}"}
                url = f"https://api.twitter.com/2/tweets/{post_id}?tweet.fields=public_metrics"
                async with session.get(url, headers=headers) as resp:
                    data = await _safe_json(resp)
                pm = ((data.get("data") or {}).get("public_metrics")) or {}
                if not pm:
                    return None
                return {
                    "views": int(pm.get("impression_count", 0)),
                    "likes": int(pm.get("like_count", 0)),
                    "reposts": int(pm.get("retweet_count", 0)),
                    "replies": int(pm.get("reply_count", 0)),
                }
            finally:
                await session.close()
        except Exception:  # noqa: BLE001 — one network's failure must not break `sync`
            return None


class RedditPublisher(BasePublisher):
    name = "reddit"
    char_limit = None
    supports_media = False

    async def list_targets(self):
        # Reddit posts go to a subreddit; default from config if present.
        from navig_social.social.types import PublishTarget

        sub = get_config("reddit", "subreddit")
        return [PublishTarget(network="reddit", target=sub or "", display=f"r/{sub}" if sub else "reddit (set subreddit)")]

    async def publish(self, target: str, post: RenderedPost) -> PublishReceipt:
        if (r := self._require_auth(target)) is not None:
            return r
        sub = (target or get_config("reddit", "subreddit") or "").lstrip("r/").strip("/")
        if not sub:
            return PublishReceipt.failure(self.name, target, "no subreddit — set one in Settings or the post target")
        title, _, selftext = post.text.partition("\n")
        try:
            session = await self._session()
            try:
                headers = {"Authorization": f"Bearer {self.token()}", "User-Agent": "navig-studio/1.0"}
                form = {"sr": sub, "kind": "self", "title": (title or post.text)[:300], "text": selftext}
                async with session.post("https://oauth.reddit.com/api/submit", data=form, headers=headers) as resp:
                    data = await resp.json()
                    url = (((data or {}).get("json") or {}).get("data") or {}).get("url")
                    if resp.status == 200 and not ((data.get("json") or {}).get("errors")):
                        return PublishReceipt.success(self.name, target, url=url)
                    return PublishReceipt.failure(self.name, target, _api_err(data))
            finally:
                await session.close()
        except Exception as exc:  # noqa: BLE001
            return PublishReceipt.failure(self.name, target, str(exc))


class LinkedInPublisher(BasePublisher):
    name = "linkedin"
    char_limit = 3000
    supports_media = False  # media needs the asset-upload flow — text/link only here
    multi_account = True

    async def publish(self, target: str, post: RenderedPost) -> PublishReceipt:
        account, dest = self._with_account(target)
        if (r := self._require_auth(target, account)) is not None:
            return r
        author = dest or self.setting("author_urn", account)
        if not author:
            return PublishReceipt.failure(self.name, target, "missing author URN — set linkedin.author_urn in Settings")
        body = {
            "author": author,
            "lifecycleState": "PUBLISHED",
            "specificContent": {
                "com.linkedin.ugc.ShareContent": {
                    "shareCommentary": {"text": post.text},
                    "shareMediaCategory": "NONE",
                }
            },
            "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"},
        }
        try:
            session = await self._session()
            try:
                headers = {"Authorization": f"Bearer {self.account_token(account)}", "X-Restli-Protocol-Version": "2.0.0",
                           "Content-Type": "application/json"}
                async with session.post("https://api.linkedin.com/v2/ugcPosts", json=body, headers=headers) as resp:
                    if resp.status in (200, 201):
                        urn = resp.headers.get("x-restli-id")
                        return PublishReceipt.success(
                            self.name, target, id=urn,
                            url=f"https://www.linkedin.com/feed/update/{urn}" if urn else None)
                    return PublishReceipt.failure(self.name, target, _api_err(await _safe_json(resp)))
            finally:
                await session.close()
        except Exception as exc:  # noqa: BLE001
            return PublishReceipt.failure(self.name, target, str(exc))


class FacebookPagePublisher(BasePublisher):
    name = "facebook"
    char_limit = None
    supports_media = False  # link posts supported; photo upload is a separate endpoint
    multi_account = True

    async def publish(self, target: str, post: RenderedPost) -> PublishReceipt:
        account, dest = self._with_account(target)
        if (r := self._require_auth(target, account)) is not None:
            return r
        page_id = dest or self.setting("page_id", account)
        if not page_id:
            return PublishReceipt.failure(self.name, target, "missing page id — set facebook.page_id in Settings")
        params = {"message": post.text, "access_token": self.account_token(account) or ""}
        if post.link:
            params["link"] = post.link
        try:
            session = await self._session()
            try:
                async with session.post(f"https://graph.facebook.com/{page_id}/feed", data=params) as resp:
                    data = await _safe_json(resp)
                    if resp.status == 200 and data.get("id"):
                        # PAGEID_POSTID resolves directly as a permalink
                        return PublishReceipt.success(
                            self.name, target, id=data["id"],
                            url=f"https://www.facebook.com/{data['id']}")
                    return PublishReceipt.failure(self.name, target, _api_err(data))
            finally:
                await session.close()
        except Exception as exc:  # noqa: BLE001
            return PublishReceipt.failure(self.name, target, str(exc))


#: Graph version for the Instagram content-publishing calls (the OAuth flow pins the same).
IG_GRAPH = "https://graph.facebook.com/v25.0"
#: Resumable upload host: a LOCAL video goes up as bytes, so no public URL is needed.
IG_RUPLOAD = "https://rupload.facebook.com/ig-api-upload/v25.0"
#: A video container is processed asynchronously; publishing before FINISHED fails.
IG_POLL_S = 3.0
IG_POLL_MAX = 100          # ~5 minutes


class InstagramPublisher(BasePublisher):
    """Feed images, Reels and Stories on an Instagram professional account.

    The surface is chosen per media item (``"surface": "feed" | "reel" | "story"``) or by a
    destination of ``reel`` / ``story``; otherwise a video is a Reel and an image a feed post.
    A media item may carry a public ``url`` or a local ``path`` — a local VIDEO is sent with
    Instagram's resumable upload, so the take never has to be hosted anywhere first. A local
    image still needs a URL (the API has no byte upload for images).
    """

    name = "instagram"
    char_limit = 2200
    supports_media = True
    multi_account = True

    async def publish(self, target: str, post: RenderedPost) -> PublishReceipt:
        account, dest = self._with_account(target)
        if (r := self._require_auth(target, account)) is not None:
            return r
        surface_hint = dest if dest in ("reel", "story", "feed") else None
        ig_id = (dest if dest and not surface_hint else None) or self.setting("ig_user_id", account)
        if not ig_id:
            return PublishReceipt.failure(self.name, target, "missing IG user id — set instagram.ig_user_id in Settings")
        media = next((m for m in post.media if m.get("url") or m.get("path")), None)
        if media is None:
            return PublishReceipt.failure(self.name, target, "Instagram needs one image or video")
        try:
            plan = ig_container_plan(media, post.text, surface_hint)
        except ValueError as exc:
            return PublishReceipt.failure(self.name, target, str(exc))
        token = self.account_token(account) or ""
        try:
            session = await self._session()
            try:
                return await self._publish_container(session, target, ig_id, token, plan, media)
            finally:
                await session.close()
        except Exception as exc:  # noqa: BLE001
            return PublishReceipt.failure(self.name, target, str(exc))

    async def _publish_container(self, session, target: str, ig_id: str, token: str,
                                 plan: dict[str, Any], media: dict[str, Any]) -> PublishReceipt:
        import asyncio
        from pathlib import Path

        # 1) the container
        async with session.post(f"{IG_GRAPH}/{ig_id}/media", data={**plan, "access_token": token}) as resp:
            cdata = await _safe_json(resp)
        creation_id = cdata.get("id")
        if not creation_id:
            return PublishReceipt.failure(self.name, target, _api_err(cdata))
        # 2) the bytes, for a local video
        if plan.get("upload_type") == "resumable":
            path = Path(media["path"])
            body = path.read_bytes()
            headers = {"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(len(body))}
            async with session.post(f"{IG_RUPLOAD}/{creation_id}", data=body, headers=headers) as up:
                udata = await _safe_json(up)
            if up.status != 200 or udata.get("success") is False:
                return PublishReceipt.failure(self.name, target, f"upload refused: {_api_err(udata)}")
        # 3) wait for a video to be processed — publishing earlier is refused
        if plan["media_type"] in ("REELS", "STORIES") and ("video_url" in plan or "upload_type" in plan):
            for _ in range(IG_POLL_MAX):
                async with session.get(f"{IG_GRAPH}/{creation_id}",
                                       params={"fields": "status_code,status", "access_token": token}) as st:
                    sdata = await _safe_json(st)
                code = sdata.get("status_code")
                if code == "FINISHED":
                    break
                if code in ("ERROR", "EXPIRED"):
                    return PublishReceipt.failure(self.name, target,
                                                  f"Instagram could not process the video: {sdata.get('status') or code}")
                await asyncio.sleep(IG_POLL_S)
            else:
                return PublishReceipt.failure(self.name, target, "Instagram was still processing the video after 5 minutes")
        # 4) publish
        async with session.post(f"{IG_GRAPH}/{ig_id}/media_publish",
                                data={"creation_id": creation_id, "access_token": token}) as resp2:
            pdata = await _safe_json(resp2)
        if resp2.status == 200 and pdata.get("id"):
            url = await _graph_permalink(session, f"{IG_GRAPH}/{pdata['id']}", token)
            return PublishReceipt.success(self.name, target, id=pdata["id"], url=url)
        return PublishReceipt.failure(self.name, target, _api_err(pdata))


def ig_container_plan(media: dict[str, Any], caption: str, surface: str | None = None) -> dict[str, Any]:
    """The ``/media`` form for one item: which surface, which source, which fields.

    A story carries no caption (the API ignores it) and a Reel is shared to the feed grid
    too, which is what a creator account expects from the app.
    """
    kind = (media.get("kind") or "").lower()
    src = str(media.get("url") or media.get("path") or "")
    is_video = kind == "video" or src.lower().split("?")[0].endswith((".mp4", ".mov", ".m4v"))
    surface = (media.get("surface") or surface or ("reel" if is_video else "feed")).lower()
    if surface not in ("feed", "reel", "story"):
        raise ValueError(f"surface is one of feed, reel, story (got {surface!r})")
    if surface == "reel" and not is_video:
        raise ValueError("a Reel needs a video")
    plan: dict[str, Any] = {}
    if surface == "reel":
        plan.update(media_type="REELS", share_to_feed="true")
    elif surface == "story":
        plan["media_type"] = "STORIES"
    elif is_video:
        raise ValueError("feed videos are published as Reels — use surface reel")
    if surface != "story" and caption:
        plan["caption"] = caption
    if media.get("url"):
        plan["video_url" if is_video else "image_url"] = media["url"]
    elif is_video:
        plan["upload_type"] = "resumable"
    else:
        raise ValueError("Instagram requires a publicly-reachable image URL (only videos upload from a local file)")
    return plan


class YouTubePublisher(BasePublisher):
    name = "youtube"
    char_limit = None
    supports_media = True
    multi_account = True

    async def publish(self, target: str, post: RenderedPost) -> PublishReceipt:
        account, _ = self._with_account(target)
        if (r := self._require_auth(target, account)) is not None:
            return r
        # YouTube's public Data API has no community-post endpoint. Video files use
        # the dedicated, account-aware `navig social upload` path instead.
        return PublishReceipt.failure(
            self.name, target,
            "YouTube text/community posting isn't available via the public API; "
            "upload video files with `navig social upload --account <channel>`",
        )


class ThreadsPublisher(BasePublisher):
    """Meta Threads — text (or single image) posts via the two-step Graph flow.

    Connect with ``navig social connect threads`` (stores the token at vault
    ``threads`` and the numeric id at ``adapters.social.threads.user_id``).
    """

    name = "threads"
    char_limit = 500
    supports_media = True
    multi_account = True
    _BASE = "https://graph.threads.net/v1.0"

    async def publish(self, target: str, post: RenderedPost) -> PublishReceipt:
        account, dest = self._with_account(target)
        if (r := self._require_auth(target, account)) is not None:
            return r
        user = dest or self.setting("user_id", account) or "me"
        token = self.account_token(account) or ""
        image_url = _first_image_url(post)
        create = {"text": post.text[:self.char_limit], "access_token": token}
        create["media_type"] = "IMAGE" if image_url else "TEXT"
        if image_url:
            create["image_url"] = image_url
        try:
            session = await self._session()
            try:
                # 1) create a media container
                async with session.post(f"{self._BASE}/{user}/threads", data=create) as resp:
                    cdata = await _safe_json(resp)
                    creation_id = cdata.get("id")
                    if not creation_id:
                        return PublishReceipt.failure(self.name, target, _api_err(cdata))
                # 2) publish it
                async with session.post(
                    f"{self._BASE}/{user}/threads_publish",
                    data={"creation_id": creation_id, "access_token": token},
                ) as resp2:
                    pdata = await _safe_json(resp2)
                    if resp2.status == 200 and pdata.get("id"):
                        url = await _graph_permalink(
                            session, f"{self._BASE}/{pdata['id']}", token)
                        return PublishReceipt.success(self.name, target, id=pdata["id"], url=url)
                    return PublishReceipt.failure(self.name, target, _api_err(pdata))
            finally:
                await session.close()
        except Exception as exc:  # noqa: BLE001
            return PublishReceipt.failure(self.name, target, str(exc))


class PinterestPublisher(BasePublisher):
    """Pinterest — create a Pin (image + description) on a board.

    A Pin is fundamentally an image, so ``post.media`` must carry a
    publicly-reachable image URL. Board comes from the post target or
    ``adapters.social.pinterest.board_id``.
    """

    name = "pinterest"
    char_limit = 800  # Pin description limit
    supports_media = True
    multi_account = True

    async def list_targets(self):
        from navig_social.social.types import PublishTarget

        board = get_config("pinterest", "board_id")
        return [PublishTarget(
            network="pinterest", target=board or "",
            display=f"board {board}" if board else "pinterest (set board_id)",
            media=True, char_limit=self.char_limit,
        )]

    async def publish(self, target: str, post: RenderedPost) -> PublishReceipt:
        account, dest = self._with_account(target)
        if (r := self._require_auth(target, account)) is not None:
            return r
        board_id = dest or self.setting("board_id", account)
        if not board_id:
            return PublishReceipt.failure(self.name, target, "missing board — set pinterest.board_id in Settings")
        image_url = _first_image_url(post)
        if not image_url:
            return PublishReceipt.failure(
                self.name, target, "Pinterest requires a publicly-reachable image URL (a Pin is an image)")
        title, body = _split_title(post.text, title_max=100)
        payload = {
            "board_id": board_id,
            "title": title[:100],
            "description": (body or post.text)[:self.char_limit],
            "media_source": {"source_type": "image_url", "url": image_url},
        }
        if post.link:
            payload["link"] = post.link
        try:
            session = await self._session()
            try:
                headers = {"Authorization": f"Bearer {self.account_token(account)}", "Content-Type": "application/json"}
                async with session.post("https://api.pinterest.com/v5/pins", json=payload, headers=headers) as resp:
                    data = await _safe_json(resp)
                    if resp.status in (200, 201) and data.get("id"):
                        pid = data["id"]
                        return PublishReceipt.success(self.name, target, id=pid,
                                                      url=f"https://www.pinterest.com/pin/{pid}/")
                    return PublishReceipt.failure(self.name, target, _api_err(data))
            finally:
                await session.close()
        except Exception as exc:  # noqa: BLE001
            return PublishReceipt.failure(self.name, target, str(exc))


class DevToPublisher(BasePublisher):
    """dev.to — publish a markdown article. The stored API key IS the token.

    The post's first line becomes the title; the rest is the markdown body.
    Auth is the ``api-key`` header (not Bearer).
    """

    name = "devto"
    char_limit = None  # it's a blog article
    supports_media = True  # main_image (cover), optional

    async def publish(self, target: str, post: RenderedPost) -> PublishReceipt:
        if (r := self._require_auth(target)) is not None:
            return r
        title, body = _split_title(post.text, title_max=250)
        if not title:
            return PublishReceipt.failure(self.name, target, "dev.to needs a title (the post's first line)")
        article: dict = {
            "title": title[:250],
            "body_markdown": body or title,
            "published": True,
        }
        # up to 4 tags (alphanumeric); dev.to rejects '#' and spaces in tags.
        tags = [t.lstrip("#").replace(" ", "").lower() for t in getattr(post, "hashtags", []) or []]
        tags = [t for t in tags if t][:4]
        if tags:
            article["tags"] = tags
        image_url = _first_image_url(post)
        if image_url:
            article["main_image"] = image_url
        if post.link:
            article["canonical_url"] = post.link
        try:
            session = await self._session()
            try:
                headers = {"api-key": self.token() or "", "Content-Type": "application/json"}
                async with session.post("https://dev.to/api/articles",
                                        json={"article": article}, headers=headers) as resp:
                    data = await _safe_json(resp)
                    if resp.status in (200, 201) and data.get("url"):
                        return PublishReceipt.success(self.name, target, id=str(data.get("id") or ""),
                                                      url=data["url"])
                    return PublishReceipt.failure(self.name, target, _api_err(data))
            finally:
                await session.close()
        except Exception as exc:  # noqa: BLE001
            return PublishReceipt.failure(self.name, target, str(exc))

    async def fetch_metrics(self, post_id: str) -> dict[str, int] | None:
        """dev.to article stats → views/likes/replies.

        The public ``/api/articles/{id}`` carries reactions and comments but not
        ``page_views_count`` — only the authenticated ``/api/articles/me/all`` list
        does, so views are read from there (paged, bounded) by the article's id.
        """
        if not self.is_configured() or not post_id:
            return None
        try:
            session = await self._session()
            try:
                headers = {"api-key": self.token() or ""}
                views: int | None = None
                per_page = 1000  # Forem's maximum page size
                for page in range(1, 11):  # bounded: up to 10,000 of the account's articles
                    async with session.get(
                        f"https://dev.to/api/articles/me/all?per_page={per_page}&page={page}",
                        headers=headers,
                    ) as resp:
                        mine = await _safe_json_list(resp)
                    if not mine:
                        break
                    hit = next((a for a in mine if isinstance(a, dict)
                                and str(a.get("id")) == str(post_id)), None)
                    if hit is not None:
                        views = int(hit.get("page_views_count") or 0)
                        break
                    if len(mine) < per_page:
                        break
                async with session.get(f"https://dev.to/api/articles/{post_id}", headers=headers) as resp:
                    data = await _safe_json(resp)
                if not isinstance(data, dict) or "id" not in data:
                    return None
                return {
                    "views": views if views is not None else int(data.get("page_views_count", 0)),
                    "likes": int(data.get("public_reactions_count", 0)),
                    "replies": int(data.get("comments_count", 0)),
                }
            finally:
                await session.close()
        except Exception:  # noqa: BLE001 — one network's failure must not break `sync`
            return None


class TelegramPublisher(BasePublisher):
    """Telegram — post to a chat/channel via the Bot API (standalone, bot-token only).

    Token from vault ``telegram``; target chat id from the post target or
    ``adapters.social.telegram.chat_id``. Distinct from the gateway's live
    ``TelegramChannel`` — this needs only a bot token (no daemon), which is what
    fan-out needs and keeps navig-social installable standalone.
    """

    name = "telegram"
    char_limit = 4096
    supports_media = False  # text posts here; media goes via the live channel / dispatcher

    async def publish(self, target: str, post: RenderedPost) -> PublishReceipt:
        if (r := self._require_auth(target)) is not None:
            return r
        chat_id = target or get_config("telegram", "chat_id")
        if not chat_id:
            return PublishReceipt.failure(self.name, target, "missing chat id — set telegram.chat_id in Settings")
        try:
            session = await self._session()
            try:
                # Render the composed markdown to Telegram HTML — consistent with the
                # gateway fan-out path (this was fragile V1 "Markdown"). Degrades to
                # plain text if core isn't importable (standalone install).
                text = post.text
                parse_mode: str | None = None
                try:
                    from navig.gateway.channels.telegram_html import (
                        MAX_MESSAGE_UTF16,
                        md_to_html,
                        split_html_for_telegram,
                    )

                    html = md_to_html(post.text)
                    chunks = split_html_for_telegram(html, max_utf16=MAX_MESSAGE_UTF16)
                    text = chunks[0] if chunks else html
                    if len(chunks) > 1:
                        logger.warning(
                            "telegram: post exceeds one message — sending the first part only"
                        )
                    parse_mode = "HTML"
                except Exception:  # noqa: BLE001 — no core / convert failed → plain text
                    text = post.text
                    if len(text) > self.char_limit:
                        logger.warning(
                            "telegram: message %d chars exceeds limit %d — truncating",
                            len(text), self.char_limit,
                        )
                        text = text[: self.char_limit]
                url = f"https://api.telegram.org/bot{self.token()}/sendMessage"
                payload = {"chat_id": chat_id, "text": text}
                if parse_mode:
                    payload["parse_mode"] = parse_mode
                async with session.post(url, json=payload) as resp:
                    data = await _safe_json(resp)
                    if resp.status == 200 and data.get("ok"):
                        mid = (data.get("result") or {}).get("message_id")
                        return PublishReceipt.success(self.name, target, id=str(mid) if mid else None)
                    return PublishReceipt.failure(self.name, target, data.get("description") or _api_err(data))
            finally:
                await session.close()
        except Exception as exc:  # noqa: BLE001
            return PublishReceipt.failure(self.name, target, str(exc))


class DiscordPublisher(BasePublisher):
    """Discord — post to a text channel through the REST API (send-only, no gateway).

    Bot token from vault ``discord``; target = channel id (or
    ``adapters.social.discord.channel_id``). Deliberately never opens a gateway
    connection: the same bot (SCHEMA's "Digital Ghost") may already be connected
    by another service, and a second session would answer its commands twice.
    Long text is split at 2000 chars; media rides as attachments on the first
    message (from ``data`` bytes or a local ``path``).
    """

    name = "discord"
    char_limit = 2000
    supports_media = True
    _API = "https://discord.com/api/v10"
    _targets_cache: tuple[float, list[PublishTarget]] | None = None
    _TARGETS_TTL = 600.0

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bot {self.token()}",
                "User-Agent": "navig-social (https://navig.run, 1.0)"}

    async def publish(self, target: str, post: RenderedPost) -> PublishReceipt:
        if (r := self._require_auth(target)) is not None:
            return r
        channel = (target or get_config("discord", "channel_id") or "").strip()
        if not channel.isdigit():
            return PublishReceipt.failure(
                self.name, target, "target must be a Discord channel id — "
                "list them with `navig social discord channels`")
        chunks = _split_text(post.text or "", self.char_limit) or [""]
        files: list[tuple[str, bytes]] = []
        for i, m in enumerate(post.media or []):
            data = await _discord_media_bytes(m)
            if data is None:
                # resolve everything BEFORE sending: a half-sent post can't be retried cleanly
                return PublishReceipt.failure(
                    self.name, target, f"could not resolve media {m.get('filename') or i}")
            files.append((m.get("filename") or f"file{i}", data))
        try:
            import aiohttp

            session = await self._session()
            try:
                first_id: str | None = None
                for n, text in enumerate(chunks):
                    url = f"{self._API}/channels/{channel}/messages"
                    payload = {"content": text,
                               "allowed_mentions": {"parse": []}}  # never ping @everyone
                    if n == 0 and files:
                        form = aiohttp.FormData()
                        form.add_field("payload_json", json.dumps(payload),
                                       content_type="application/json")
                        for j, (fname, data) in enumerate(files):
                            form.add_field(f"files[{j}]", data, filename=fname)
                        req = session.post(url, data=form, headers=self._headers())
                    else:
                        req = session.post(url, json=payload, headers=self._headers())
                    async with req as resp:
                        data = await _safe_json(resp)
                        if resp.status not in (200, 201) or not data.get("id"):
                            msg = data.get("message") or _api_err(data)
                            if first_id:  # an earlier chunk went out — say so honestly
                                msg = f"partial: first part sent ({first_id}), then: {msg}"
                            return PublishReceipt.failure(self.name, target, msg)
                        first_id = first_id or str(data["id"])
                guild = await self._guild_of(session, channel)
                link = (f"https://discord.com/channels/{guild}/{channel}/{first_id}"
                        if guild else None)
                return PublishReceipt.success(self.name, target, id=first_id, url=link)
            finally:
                await session.close()
        except Exception as exc:  # noqa: BLE001
            return PublishReceipt.failure(self.name, target, str(exc))

    async def _guild_of(self, session, channel: str) -> str | None:
        try:
            async with session.get(f"{self._API}/channels/{channel}",
                                   headers=self._headers()) as resp:
                data = await _safe_json(resp)
                return str(data["guild_id"]) if data.get("guild_id") else None
        except Exception:  # noqa: BLE001 — only the link depends on it
            return None

    async def list_targets(self) -> list[PublishTarget]:
        """Text/announcement channels in every guild the bot is in (cached 10 min)."""
        import time

        if not self.is_configured():
            return []
        cached = DiscordPublisher._targets_cache
        if cached and time.monotonic() - cached[0] < self._TARGETS_TTL:
            return cached[1]
        out: list[PublishTarget] = []
        session = await self._session()
        try:
            async with session.get(f"{self._API}/users/@me/guilds",
                                   headers=self._headers()) as resp:
                guilds = await _safe_json_list(resp)
            for g in guilds:
                async with session.get(f"{self._API}/guilds/{g['id']}/channels",
                                       headers=self._headers()) as resp:
                    chans = await _safe_json_list(resp)
                for c in sorted(chans, key=lambda c: c.get("position") or 0):
                    if c.get("type") in (0, 5):  # GUILD_TEXT, GUILD_ANNOUNCEMENT
                        out.append(PublishTarget(
                            network=self.name, target=str(c["id"]),
                            display=f"{g.get('name') or g['id']} · #{c.get('name')}",
                            media=True, char_limit=self.char_limit))
        except Exception as exc:  # noqa: BLE001 — listing is advisory
            logger.debug("discord list_targets failed: %s", exc)
        finally:
            await session.close()
        DiscordPublisher._targets_cache = (time.monotonic(), out)
        return out


# ── helpers ───────────────────────────────────────────────────


def _split_text(text: str, limit: int) -> list[str]:
    """Split on paragraph/line/space boundaries so no chunk exceeds *limit*."""
    out: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = max(rest.rfind("\n\n", 0, limit), rest.rfind("\n", 0, limit),
                  rest.rfind(" ", 0, limit))
        if cut <= 0:
            cut = limit
        out.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        out.append(rest)
    return out


async def _discord_media_bytes(m: dict[str, Any]) -> bytes | None:
    try:
        from navig.messaging.attachments import attachment_bytes  # SSRF-guarded urls

        return await attachment_bytes(m)
    except ImportError:  # standalone install: bytes or a local path only
        data = m.get("data")
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
        path = m.get("path")
        if path:
            from pathlib import Path

            try:
                return Path(path).read_bytes()
            except OSError:
                return None
        return None


async def _safe_json_list(resp) -> list[dict]:
    try:
        data = await resp.json(content_type=None)
    except Exception:  # noqa: BLE001
        return []
    return data if isinstance(data, list) else []


def _first_image_url(post: RenderedPost) -> str | None:
    """First publicly-reachable image URL in the post's media, or None."""
    for m in getattr(post, "media", None) or []:
        url = m.get("url") if isinstance(m, dict) else None
        if url:
            return url
    return None


def _split_title(text: str, *, title_max: int = 100) -> tuple[str, str]:
    """Split *text* into (title, body). Title = first non-empty line (trimmed to
    *title_max*); body = everything after it. If it's a single line longer than
    *title_max*, the whole thing is the title and the body is empty."""
    text = (text or "").strip()
    if not text:
        return "", ""
    first, sep, rest = text.partition("\n")
    first = first.strip()
    if sep:  # multi-line: first line is the title, the remainder is the body
        return first[:title_max], rest.strip()
    if len(first) <= title_max:  # short single line: title only, no body
        return first, ""
    # overlong single line: truncated head is the title, full text is the body
    # (so no content is silently dropped)
    return first[:title_max], text


async def _safe_json(resp) -> dict:
    try:
        return await resp.json()
    except Exception:  # noqa: BLE001
        return {}


async def _graph_permalink(session, node_url: str, token: str) -> str | None:
    """Best-effort ``permalink`` lookup for a just-published Instagram/Threads node.

    The publish already succeeded, so this never fails it: any error → ``None``
    (the receipt keeps its id; only the clickable link is missing).
    """
    try:
        async with session.get(node_url, params={"fields": "permalink",
                                                 "access_token": token}) as resp:
            data = await _safe_json(resp)
            link = data.get("permalink") if resp.status == 200 else None
            return str(link) if link else None
    except Exception:  # noqa: BLE001 — a missing link must not undo a delivered post
        return None


def _api_err(data: dict) -> str:
    if not isinstance(data, dict):
        return "API error"
    err = data.get("error")
    if isinstance(err, dict):
        return err.get("message") or err.get("error_description") or str(err)
    if isinstance(err, str):
        return err
    if data.get("errors"):
        return str(data["errors"])
    return str(data) if data else "API error"


# Every built-in publisher class — consumed by the registry.
BUILTIN_PUBLISHERS = [
    TwitterPublisher,
    RedditPublisher,
    LinkedInPublisher,
    FacebookPagePublisher,
    InstagramPublisher,
    YouTubePublisher,
    ThreadsPublisher,
    PinterestPublisher,
    DevToPublisher,
    TelegramPublisher,
    DiscordPublisher,
]
