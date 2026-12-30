"""`navig r2` — read and write single objects in a Cloudflare R2 bucket over its S3 endpoint.

Built for release channels (desktop installers, their signatures, updater manifests),
where a bucket-scoped API token is the only credential and Wrangler refuses it.

Read-only by default: `head` and `verify` never write. `put` uploads only with `--approve`;
without it, it prints what it would do. Credentials come from the environment
(R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY) or from NAVIG's vault, and are
never printed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

import typer

from navig_r2 import s3

app = typer.Typer(
    name="r2",
    help="Read and write single objects in a Cloudflare R2 bucket (S3 endpoint, vault credentials).",
    no_args_is_help=True,
    add_completion=False,
)

ACCOUNT_REF = typer.Option("schema-r2/account_id", "--account-ref", help="Vault ref of the account id.")
TOKEN_REF = typer.Option(
    "cloudflare/r2_desktop_updates", "--token-ref", help="Vault ref of a bucket-scoped Cloudflare API token."
)
TOKEN_PROFILE = typer.Option("r2-desktop-updates", "--token-profile", help="Vault profile of the token.")
TOKEN_ID = typer.Option(
    None,
    "--token-id",
    envvar="R2_TOKEN_ID",
    help="The API token's id (its S3 access key id). Not secret.",
)


def _vault(ref: str, profile: str | None = None) -> str:
    exe = shutil.which("navig")
    if not exe:
        raise s3.R2Error("navig is not on PATH; set R2_ACCOUNT_ID / R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY instead")
    cmd = [exe, "vault", "get", ref, "--raw"] + (["-P", profile] if profile else [])
    out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    value = (out.stdout or "").strip()
    if out.returncode != 0 or not value:
        raise s3.R2Error(f"vault ref {ref!r} is empty or unreadable")
    return value


def credentials(account_ref: str, token_ref: str, token_profile: str, token_id: str | None) -> s3.Credentials:
    env = os.environ
    if env.get("R2_ACCOUNT_ID") and env.get("R2_ACCESS_KEY_ID") and env.get("R2_SECRET_ACCESS_KEY"):
        return s3.Credentials(env["R2_ACCOUNT_ID"], env["R2_ACCESS_KEY_ID"], env["R2_SECRET_ACCESS_KEY"])
    if not token_id:
        raise s3.R2Error("pass --token-id (the API token's id) or set R2_TOKEN_ID")
    return s3.Credentials(
        account_id=_vault(account_ref),
        access_key_id=token_id,
        secret_access_key=s3.secret_from_api_token(_vault(token_ref, token_profile or None)),
    )


def _emit(data: dict, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(data, indent=2, default=str))
        return
    for k, v in data.items():
        typer.echo(f"  {k:<14} {v}")


def _fail(exc: Exception) -> None:
    typer.secho(str(exc), fg=typer.colors.RED, err=True)
    raise typer.Exit(2)


@app.command("head")
def head_cmd(
    bucket: str = typer.Argument(..., help="Bucket name."),
    key: str = typer.Argument(..., help="Object key."),
    account_ref: str = ACCOUNT_REF,
    token_ref: str = TOKEN_REF,
    token_profile: str = TOKEN_PROFILE,
    token_id: str = TOKEN_ID,
    json_: bool = typer.Option(False, "--json"),
) -> None:
    """Does the object exist, and how big is it? Read-only."""
    try:
        data = s3.head(credentials(account_ref, token_ref, token_profile, token_id), bucket, key)
    except s3.R2Error as exc:
        _fail(exc)
    _emit({"bucket": bucket, "key": key, **data}, json_)
    raise typer.Exit(0 if data["exists"] else 1)


@app.command("put")
def put_cmd(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="Local file to upload."),
    bucket: str = typer.Argument(..., help="Bucket name."),
    key: str = typer.Argument(..., help="Object key."),
    content_type: str = typer.Option(None, "--content-type", help="e.g. application/json"),
    approve: bool = typer.Option(False, "--approve", help="Required to write. Without it: a dry run."),
    overwrite: bool = typer.Option(False, "--overwrite", help="Allow replacing an existing object."),
    account_ref: str = ACCOUNT_REF,
    token_ref: str = TOKEN_REF,
    token_profile: str = TOKEN_PROFILE,
    token_id: str = TOKEN_ID,
    json_: bool = typer.Option(False, "--json"),
) -> None:
    """Upload one file. Refuses to replace an object unless --overwrite; writes only with --approve."""
    try:
        creds = credentials(account_ref, token_ref, token_profile, token_id)
        before = s3.head(creds, bucket, key)
        plan = {
            "bucket": bucket,
            "key": key,
            "file": str(file),
            "size": file.stat().st_size,
            "sha256": s3.sha256_file(str(file)),
            "replaces": before["exists"],
        }
        if before["exists"] and not overwrite:
            raise s3.R2Error(f"{bucket}/{key} already exists ({before['size']} bytes); pass --overwrite to replace it")
        if not approve:
            _emit({**plan, "written": False, "note": "dry run: pass --approve to upload"}, json_)
            raise typer.Exit(0)
        result = s3.put(creds, bucket, key, str(file), content_type)
        after = s3.head(creds, bucket, key)
        if not after["exists"] or after["size"] != plan["size"]:
            raise s3.R2Error(f"upload reported HTTP {result['status']} but the object reads back as {after}")
    except s3.R2Error as exc:
        _fail(exc)
    _emit({**plan, "written": True, "etag": after["etag"]}, json_)


@app.command("verify")
def verify_cmd(
    url: str = typer.Argument(..., help="Public URL the object is served from."),
    file: Path = typer.Option(..., "--file", exists=True, dir_okay=False, help="Local file it must match."),
    json_: bool = typer.Option(False, "--json"),
) -> None:
    """Download a public URL and compare its SHA-256 with a local file. Read-only."""
    import hashlib

    want = s3.sha256_file(str(file))
    h = hashlib.sha256()
    size = 0
    req = urllib.request.Request(url, headers={"User-Agent": "navig-r2"})
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            status = resp.status
            for chunk in iter(lambda: resp.read(1 << 20), b""):
                h.update(chunk)
                size += len(chunk)
    except Exception as exc:  # noqa: BLE001 - any fetch failure is a failed verification
        _fail(s3.R2Error(f"GET {url} failed: {exc}"))
    got = h.hexdigest()
    data = {"url": url, "status": status, "size": size, "sha256": got, "expected": want, "match": got == want}
    _emit(data, json_)
    raise typer.Exit(0 if data["match"] else 1)


def main() -> None:
    app()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(app())
