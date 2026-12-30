"""Minimal S3-compatible client for Cloudflare R2: HEAD and PUT, signed with AWS SigV4.

Standard library only. R2's S3 endpoint is ``https://<account_id>.r2.cloudflarestorage.com``
and its region is always ``auto``. Objects are addressed path-style: ``/<bucket>/<key>``.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

REGION = "auto"
SERVICE = "s3"


class R2Error(RuntimeError):
    """A request R2 refused, or a usage error before any request was sent."""


@dataclass(frozen=True)
class Credentials:
    account_id: str
    access_key_id: str
    secret_access_key: str

    @property
    def host(self) -> str:
        return f"{self.account_id}.r2.cloudflarestorage.com"


def secret_from_api_token(token_value: str) -> str:
    """R2's S3 secret for a Cloudflare API token is the SHA-256 hex of the token value."""
    return hashlib.sha256(token_value.strip().encode()).hexdigest()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _quote_key(key: str) -> str:
    return urllib.parse.quote(key, safe="/-_.~")


def object_path(bucket: str, key: str) -> str:
    if not bucket or "/" in bucket:
        raise R2Error(f"invalid bucket name: {bucket!r}")
    key = key.lstrip("/")
    if not key or ".." in key.split("/"):
        raise R2Error(f"invalid object key: {key!r}")
    return f"/{bucket}/{_quote_key(key)}"


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sign(
    method: str,
    host: str,
    path: str,
    payload_sha256: str,
    creds: Credentials,
    *,
    extra_headers: dict[str, str] | None = None,
    now: _dt.datetime | None = None,
    region: str = REGION,
) -> dict[str, str]:
    """Return the headers for a SigV4-signed request (no query string)."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    headers = {"host": host, "x-amz-content-sha256": payload_sha256, "x-amz-date": amz_date}
    for k, v in (extra_headers or {}).items():
        headers[k.lower()] = v.strip()
    names = sorted(headers)
    canonical = "\n".join(
        [method, path, "", "".join(f"{n}:{headers[n]}\n" for n in names), ";".join(names), payload_sha256]
    )
    scope = f"{day}/{region}/{SERVICE}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = _hmac(("AWS4" + creds.secret_access_key).encode(), day)
    for part in (region, SERVICE, "aws4_request"):
        k = _hmac(k, part)
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={creds.access_key_id}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    return headers


def _send(method: str, creds: Credentials, path: str, body: bytes | None, headers: dict[str, str]):
    req = urllib.request.Request(f"https://{creds.host}{path}", data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            return resp.status, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        if method == "HEAD" and exc.code == 404:
            return 404, dict(exc.headers or {})
        detail = exc.read().decode("utf-8", "replace")[:300] if method != "HEAD" else ""
        raise R2Error(f"{method} {path} -> HTTP {exc.code} {detail}".strip()) from None


def head(creds: Credentials, bucket: str, key: str) -> dict:
    path = object_path(bucket, key)
    empty = hashlib.sha256(b"").hexdigest()
    status, hdrs = _send("HEAD", creds, path, None, sign("HEAD", creds.host, path, empty, creds))
    lower = {k.lower(): v for k, v in hdrs.items()}
    return {
        "exists": status == 200,
        "status": status,
        "size": int(lower["content-length"]) if status == 200 and "content-length" in lower else None,
        "etag": lower.get("etag", "").strip('"') or None,
        "content_type": lower.get("content-type"),
        "last_modified": lower.get("last-modified"),
    }


def put(creds: Credentials, bucket: str, key: str, file_path: str, content_type: str | None = None) -> dict:
    """Upload one file. The whole file is read into memory (fine for installers up to a few hundred MB)."""
    path = object_path(bucket, key)
    with open(file_path, "rb") as fh:
        body = fh.read()
    digest = hashlib.sha256(body).hexdigest()
    extra = {"content-length": str(len(body))}
    if content_type:
        extra["content-type"] = content_type
    headers = sign("PUT", creds.host, path, digest, creds, extra_headers=extra)
    status, hdrs = _send("PUT", creds, path, body, headers)
    lower = {k.lower(): v for k, v in hdrs.items()}
    return {"status": status, "size": len(body), "sha256": digest, "etag": lower.get("etag", "").strip('"') or None}
