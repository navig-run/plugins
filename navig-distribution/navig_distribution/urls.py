"""URL identity and tracked links.

Two different questions, kept apart on purpose:

* **Identity** — "is this the same destination?" Aggressive normalisation:
  lower-case host, no ``www.``, no fragment, no tracking parameters, sorted
  query. Two spellings of one form must collapse to one key, or duplicate
  detection silently fails.
* **Arrival** — "can I count the visit?" Additive: the published link carries
  ``ref`` plus the UTM family. A link that cannot be counted is a post that
  cannot be judged, so a tracked link requires a ref slug.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "ref", "ref_src", "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid",
    "igshid", "yclid", "si",
}

_REF_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


class UrlError(ValueError):
    """Raised for a non-absolute URL instead of guessing a base."""


def normalize_url(raw: str) -> str:
    parts = urlsplit((raw or "").strip())
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise UrlError(f"not an absolute http(s) URL: {raw!r}")
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if (parts.scheme == "http" and host.endswith(":80")) or host.endswith(":443"):
        host = host.rsplit(":", 1)[0]
    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunsplit((parts.scheme, host, path, parts.query, ""))


def canonical_key(raw: str) -> str:
    """Identity key: normalised URL minus every tracking parameter."""
    normal = normalize_url(raw)
    parts = urlsplit(normal)
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in TRACKING_PARAMS]
    kept.sort()
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), ""))


def same_channel(a: str, b: str) -> bool:
    try:
        return canonical_key(a) == canonical_key(b)
    except UrlError:
        return False


def is_ref_slug(value: str) -> bool:
    return bool(_REF_RE.match(value or ""))


def build_tracked_url(
    base: str,
    *,
    ref: str,
    campaign: str,
    source: str,
    medium: str = "directory",
    content: str | None = None,
) -> str:
    """Append the funnel ref and the UTM family to ``base``.

    ``ref`` and ``campaign`` must be slugs — attribution that cannot be joined
    later is worse than none, because it looks like evidence.
    """
    if not is_ref_slug(ref):
        raise UrlError(f"ref must be a slug (a-z0-9-), got {ref!r}")
    if not is_ref_slug(campaign):
        raise UrlError(f"campaign must be a slug (a-z0-9-), got {campaign!r}")
    parts = urlsplit(normalize_url(base))
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in TRACKING_PARAMS]
    query += [("ref", ref), ("utm_source", source), ("utm_medium", medium),
              ("utm_campaign", campaign)]
    if content:
        query.append(("utm_content", content))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def read_ref(raw: str) -> str | None:
    """The ``ref`` parameter of a URL, or None when the link is unattributable."""
    try:
        query = dict(parse_qsl(urlsplit(raw or "").query))
    except ValueError:
        return None
    return query.get("ref")


def is_loopback(url: str) -> bool:
    """Browser automation may only drive a local target."""
    host = (urlsplit(url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}
