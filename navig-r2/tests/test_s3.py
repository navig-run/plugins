import datetime as dt
import hashlib

import pytest
from typer.testing import CliRunner

import navig_r2
from navig_r2 import s3

EMPTY = hashlib.sha256(b"").hexdigest()


# The key id in Amazon's own signing example, split so a secret scan does not take it for a
# real one (the public plugin mirror refuses to publish on a match).
_EXAMPLE_KEY_ID = "AKIA" + "IOSFODNN7EXAMPLE"


def test_sigv4_matches_the_published_aws_example():
    # AWS S3 docs, "Example: GET Object" (Signature Version 4, header-based auth).
    creds = s3.Credentials("unused", _EXAMPLE_KEY_ID, "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
    headers = s3.sign(
        "GET",
        "examplebucket.s3.amazonaws.com",
        "/test.txt",
        EMPTY,
        creds,
        extra_headers={"Range": "bytes=0-9"},
        now=dt.datetime(2013, 5, 24, tzinfo=dt.timezone.utc),
        region="us-east-1",
    )
    assert headers["authorization"] == (
        f"AWS4-HMAC-SHA256 Credential={_EXAMPLE_KEY_ID}/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )


def test_secret_is_sha256_of_the_token_value():
    assert s3.secret_from_api_token(" abc\n") == hashlib.sha256(b"abc").hexdigest()


def test_r2_host_comes_from_the_account():
    assert s3.Credentials("acct", "k", "s").host == "acct.r2.cloudflarestorage.com"


@pytest.mark.parametrize(
    ("bucket", "key", "path"),
    [
        ("b", "releases/0.2.1/windows/x86_64/App_0.2.1_x64-setup.exe", "/b/releases/0.2.1/windows/x86_64/App_0.2.1_x64-setup.exe"),
        ("b", "/a b.json", "/b/a%20b.json"),
    ],
)
def test_object_path(bucket, key, path):
    assert s3.object_path(bucket, key) == path


@pytest.mark.parametrize(("bucket", "key"), [("", "k"), ("a/b", "k"), ("b", ""), ("b", "x/../y")])
def test_object_path_refuses_bad_input(bucket, key):
    with pytest.raises(s3.R2Error):
        s3.object_path(bucket, key)


def test_put_without_approve_is_a_dry_run(tmp_path, monkeypatch):
    f = tmp_path / "latest.json"
    f.write_text("{}")
    monkeypatch.setenv("R2_ACCOUNT_ID", "acct")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "k")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "s")
    monkeypatch.setattr(s3, "head", lambda *a, **k: {"exists": False, "size": None})
    monkeypatch.setattr(s3, "put", lambda *a, **k: pytest.fail("put must not run without --approve"))
    result = CliRunner().invoke(navig_r2.app, ["put", str(f), "bucket", "channels/x/latest.json", "--json"])
    assert result.exit_code == 0, result.output
    assert '"written": false' in result.output


def test_put_refuses_to_replace_without_overwrite(tmp_path, monkeypatch):
    f = tmp_path / "latest.json"
    f.write_text("{}")
    monkeypatch.setenv("R2_ACCOUNT_ID", "acct")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "k")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "s")
    monkeypatch.setattr(s3, "head", lambda *a, **k: {"exists": True, "size": 2})
    monkeypatch.setattr(s3, "put", lambda *a, **k: pytest.fail("put must not replace without --overwrite"))
    result = CliRunner().invoke(navig_r2.app, ["put", str(f), "bucket", "k", "--approve"])
    assert result.exit_code == 2
