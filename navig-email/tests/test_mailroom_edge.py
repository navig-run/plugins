"""navig ↔ the edge Worker: config resolution, bearer auth, send-as guard, CLI exit codes."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from navig_email import edge as E  # noqa: E402
from navig_email.commands.email import email_app  # noqa: E402
from navig_email.space import MailroomPaths  # noqa: E402
from typer.testing import CliRunner  # noqa: E402

runner = CliRunner()
URL = "https://cybesis-mailroom.example.workers.dev"


@pytest.fixture(autouse=True)
def _isolated_global_config(tmp_path, monkeypatch):
    """Never read the operator's ``~/.navig`` config from this module.

    ``edge_config`` deliberately falls back to the GLOBAL config when a space has no
    ``mailroom.edge`` block, so on a machine where the owner has mailroom configured
    both "unconfigured" tests passed by accident — and with ``NAVIG_CONFIG_DIR``
    inherited from the session they resolved the live tree. Point them at empty and
    drop the config singleton the rest of the suite may already have built.
    """
    from navig.config import reset_config_manager

    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    reset_config_manager()
    yield
    reset_config_manager()


@pytest.fixture
def space(tmp_path) -> Path:
    root = tmp_path / "space"
    (root / ".navig").mkdir(parents=True)
    (root / ".navig" / "config.yaml").write_text(
        f"mailroom:\n  edge:\n    url: {URL}\n    worker: cybesis-mailroom\n    domain: studio.example\n",
        encoding="utf-8",
    )
    return root


class _Resp:
    def __init__(self, status: int, payload):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture
def http(monkeypatch):
    calls: list[tuple[str, str, dict]] = []
    # Patch the vault accessor, not edge_token: reads go through read_token() and a test
    # must never reach the real vault (it did, and printed a live token into the failure).
    monkeypatch.setattr(E, "_vault_secret", lambda label: "tok-123")

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append(("GET", url, {"params": params, "headers": headers}))
        if url.endswith("/health"):
            return _Resp(
                200, {"ok": True, "worker": "cybesis-mailroom", "sending": True}
            )
        if url.endswith("/stats"):
            return _Resp(
                200,
                {
                    "days": params["days"],
                    "total": 2,
                    "forwarded": 2,
                    "notified": 1,
                    "by_alias": {"support": 2},
                    "by_tag": {"support": 2, "facture": 1},
                    "by_day": {"2026-09-20": 2},
                    "top_domains": [["x.io", 2]],
                },
            )
        if url.endswith("/events"):
            return _Resp(
                200,
                {
                    "events": [
                        {
                            "ts": "2026-09-20T10:00:00Z",
                            "alias": "support",
                            "from_name": "A",
                            "subject": "S",
                            "tags": "support",
                            "forwarded": 1,
                            "notified": 1,
                        }
                    ]
                },
            )
        return _Resp(404, {"error": "not found"})

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(("POST", url, {"json": json, "headers": headers}))
        if not str(json.get("from", "support@studio.example")).endswith("@studio.example"):
            return _Resp(400, {"error": "from must be an @studio.example address"})
        return _Resp(200, {"ok": True, "result": {"messageId": "<m@studio.example>"}})

    monkeypatch.setattr(E.httpx, "get", fake_get)
    monkeypatch.setattr(E.httpx, "post", fake_post)
    return calls


def test_edge_url_from_space_config_and_missing(space, tmp_path):
    assert E.edge_url(MailroomPaths(space)) == URL
    bare = tmp_path / "bare"
    (bare / ".navig").mkdir(parents=True)
    with pytest.raises(E.EdgeNotConfigured):
        E.edge_url(MailroomPaths(bare))


def test_calls_carry_the_bearer_and_send_threads(space, http):
    paths = MailroomPaths(space)
    assert E.health(paths)["sending"] is True
    st = E.stats(paths, days=3)
    assert st["total"] == 2 and http[-1][2]["params"] == {"days": 3}
    assert http[-1][2]["headers"]["Authorization"] == "Bearer tok-123"
    assert E.events(paths, limit=5)[0]["alias"] == "support"
    res = E.send(
        paths, to="a@b.c", subject="Re: x", text="hi", in_reply_to="<orig@b.c>"
    )
    assert res["ok"] and http[-1][2]["json"]["in_reply_to"] == "<orig@b.c>"
    with pytest.raises(RuntimeError):
        E.send(paths, to="a@b.c", subject="x", text="y", from_addr="me@gmail.com")


def test_stats_sends_explicit_bounds_when_given(space, http):
    from datetime import date

    E.stats(MailroomPaths(space), days=7, since=date(2026, 1, 1), until=date(2026, 1, 8))
    assert http[-1][2]["params"] == {"days": 7, "since": "2026-01-01", "until": "2026-01-08"}


def test_stats_renderers(space):
    st = {
        "days": 7,
        "total": 3,
        "forwarded": 3,
        "notified": 2,
        "by_alias": {"support": 2, "spam": 1},
        "by_tag": {"support": 2, "facture": 1},
        "top_domains": [["x.io", 2]],
    }
    md = E.stats_markdown(st, url=URL)
    assert "| support@ | 2 |" in md and "| x.io | 2 |" in md
    tg = E.stats_telegram(st)
    assert "support@ 2" in tg and "#facture 1" in tg


def _run(*args):
    return runner.invoke(email_app, list(args))


def test_cli_edge_status_stats_events(space, http):
    res = _run("edge", "status", "--space", str(space))
    assert res.exit_code == 0 and "sending=yes" in res.output
    res = _run("edge", "stats", "--space", str(space), "--days", "3", "--json")
    assert res.exit_code == 0 and '"total": 2' in res.output
    res = _run("edge", "events", "--space", str(space), "-n", "1")
    assert res.exit_code == 0 and "support@" in res.output


def test_cli_send_via_cloudflare_guards_and_sends(space, http):
    res = _run(
        "send",
        "--via",
        "cloudflare",
        "--to",
        "a@b.c",
        "--subject",
        "s",
        "--body",
        "b",
        "--space",
        str(space),
    )
    assert res.exit_code == 2  # --yes required
    res = _run(
        "send",
        "--via",
        "cloudflare",
        "--to",
        "a@b.c",
        "--subject",
        "s",
        "--body",
        "b",
        "--draft",
        "--yes",
    )
    assert res.exit_code == 2  # drafts are Gmail-only
    res = _run(
        "send",
        "--via",
        "cloudflare",
        "--to",
        "a@b.c",
        "--subject",
        "s",
        "--body",
        "b",
        "--space",
        str(space),
        "--yes",
    )
    assert res.exit_code == 0 and "Sent to a@b.c" in res.output
    res = _run(
        "edge",
        "send",
        "--to",
        "a@b.c",
        "--subject",
        "s",
        "--body",
        "b",
        "--space",
        str(space),
        "--yes",
        "--from",
        "legal@studio.example",
    )
    assert res.exit_code == 0 and http[-1][2]["json"]["from"] == "legal@studio.example"


def test_cli_edge_unconfigured_exits_1(tmp_path):
    bare = tmp_path / "bare"
    (bare / ".navig").mkdir(parents=True)
    res = _run("edge", "status", "--space", str(bare))
    assert res.exit_code == 1 and "edge URL" in res.output


ACCOUNTS_YAML = """version: 1
accounts:
  - id: cybesis
    address: studio@example.com
    default: true
    aliases:
      - { address: support@studio.example, notify: true }
      - { address: billing@studio.example, notify: true }
      - { address: spam@studio.example, notify: false }
      - { address: dev@studio.example }
  - id: other
    address: other@example.com
    aliases:
      - { address: x@other.example, notify: true }
"""


class TestNotifyAliasesFromAccounts:
    def _space(self, tmp_path) -> MailroomPaths:
        root = tmp_path / "space"
        (root / ".navig").mkdir(parents=True)
        (root / "mailroom").mkdir()
        (root / "mailroom" / "accounts.yaml").write_text(ACCOUNTS_YAML, encoding="utf-8")
        return MailroomPaths(root)

    def test_only_notify_true_aliases_of_the_default_account(self, tmp_path):
        paths = self._space(tmp_path)
        assert E.notify_aliases(paths) == ["support", "billing"]
        assert E.default_account(E.read_accounts(paths))["id"] == "cybesis"

    def test_deploy_vars_carry_the_list_and_the_forward_target(self, tmp_path):
        paths = self._space(tmp_path)
        assert E.deploy_vars(paths) == {
            "NOTIFY_ALIASES": "support,billing",
            "FORWARD_TO": "studio@example.com",
        }
        assert E.deploy_vars(None) == {}

    def test_missing_or_broken_accounts_yaml_yields_no_overrides(self, tmp_path):
        bare = tmp_path / "bare"
        (bare / ".navig").mkdir(parents=True)
        assert E.deploy_vars(MailroomPaths(bare)) == {}
        (bare / "mailroom").mkdir()
        (bare / "mailroom" / "accounts.yaml").write_text("not: [a mapping\n", encoding="utf-8")
        assert E.notify_aliases(MailroomPaths(bare)) == []

    def test_deploy_passes_the_vars_to_wrangler(self, tmp_path, monkeypatch):
        paths = self._space(tmp_path)
        seen: dict = {}

        class _R:
            returncode = 0
            stdout = b"Deployed"
            stderr = b""

        def fake_run(argv, **kw):
            seen["argv"] = argv
            return _R()

        monkeypatch.setattr(E.subprocess, "run", fake_run)
        monkeypatch.setattr(E, "_ensure_worker_deps", lambda d, env: (0, ""))
        code, out, overrides = E.deploy(paths=paths)
        assert code == 0 and "Deployed" in out
        assert overrides["NOTIFY_ALIASES"] == "support,billing"
        assert "--var" in seen["argv"] and "NOTIFY_ALIASES:support,billing" in seen["argv"]
        assert "--dry-run" not in seen["argv"]

    @pytest.mark.parametrize("live", ["me@example.com", ""], ids=["known", "unknown"])
    def test_a_deploy_never_forwards_to_the_placeholder(self, tmp_path, monkeypatch, live):
        """wrangler.jsonc carries you@example.com: without accounts.yaml it replaced the real address."""
        bare = tmp_path / "bare"
        (bare / ".navig").mkdir(parents=True)
        calls: list[list[str]] = []

        def fake_run(argv, **kw):
            calls.append(argv)
            out = {"versions": [{"version_id": "v1"}]} if "status" in argv else {
                "resources": {"bindings": [{"name": "FORWARD_TO", "text": live}]}}
            return type("R", (), {"returncode": 0, "stdout": json.dumps(out).encode(), "stderr": b""})()

        monkeypatch.setattr(E.subprocess, "run", fake_run)
        monkeypatch.setattr(E, "_ensure_worker_deps", lambda d, env: (0, ""))
        if live:
            assert E.deploy(paths=MailroomPaths(bare))[2] == {"FORWARD_TO": live}
            assert f"FORWARD_TO:{live}" in calls[-1] and "deploy" in calls[-1]
        else:
            with pytest.raises(E.EdgeNotConfigured, match="forward address"):
                E.deploy(paths=MailroomPaths(bare))
            assert not any("deploy" in c for c in calls)

    def test_announce_works_beside_the_url_or_in_the_space(self, tmp_path, monkeypatch):
        import navig.config

        shared = {"mailroom": {"edge": {"url": "https://w.example"}}}
        monkeypatch.setattr(navig.config, "get_config_manager", lambda: type("C", (), {"global_config": shared})())
        paths = self._space(tmp_path)
        assert not E.watch_announces(paths)
        (tmp_path / "space" / ".navig" / "config.yaml").write_text(
            "mailroom:\n  edge:\n    announce: watch\n", encoding="utf-8")
        paths = MailroomPaths(tmp_path / "space")
        assert E.watch_announces(paths) and E.edge_url(paths) == "https://w.example"
        assert E.deploy_vars(paths)["NOTIFY_ALIASES"] == "none"
        shared["mailroom"]["edge"]["announce"] = "watch"
        assert E.watch_announces(None)


class TestWorkerShipsWithThePackage:
    def test_the_worker_source_lives_in_the_package_and_is_declared_as_package_data(self):
        package = Path(E.__file__).resolve().parent
        assert E.edge_dir() == package / "edge_worker"
        pyproject = (package.parent / "pyproject.toml").read_text(encoding="utf-8")
        for name in ("wrangler.jsonc", "package.json", "package-lock.json"):
            assert (E.edge_dir() / name).is_file()
            assert f'"edge_worker/{name}"' in pyproject
        assert (E.edge_dir() / "src" / "index.js").is_file()
        assert '"edge_worker/src/*.js"' in pyproject

    def test_a_fresh_install_runs_npm_ci_once_before_wrangler(self, tmp_path, monkeypatch):
        calls: list = []

        class _R:
            returncode = 0
            stdout = stderr = b""

        monkeypatch.setattr(E.subprocess, "run", lambda argv, **kw: calls.append(argv) or _R())
        assert E._ensure_worker_deps(tmp_path, {})[0] == 0
        assert [a[1:] for a in calls] == [["ci"]]
        (tmp_path / "node_modules" / "postal-mime").mkdir(parents=True)
        E._ensure_worker_deps(tmp_path, {})
        assert len(calls) == 1


class TestTokenScopes:
    def test_reads_prefer_the_read_only_token(self, tmp_path, monkeypatch):
        root = tmp_path / "space"
        (root / ".navig").mkdir(parents=True)
        (root / ".navig" / "config.yaml").write_text(
            f"mailroom:\n  edge:\n    url: {URL}\n", encoding="utf-8"
        )
        paths = MailroomPaths(root)
        store = {E.TOKEN_LABEL: "FULL", E.READ_TOKEN_LABEL: "READ"}
        monkeypatch.setattr(E, "_vault_secret", lambda label: store.get(label, ""))
        seen: list = []

        def fake_get(url, params=None, headers=None, timeout=None):
            seen.append(headers["Authorization"])
            return _Resp(200, {"days": 7, "total": 0, "by_alias": {}, "by_tag": {}, "top_domains": []})

        def fake_post(url, json=None, headers=None, timeout=None):
            seen.append(headers["Authorization"])
            return _Resp(200, {"ok": True, "result": {}})

        monkeypatch.setattr(E.httpx, "get", fake_get)
        monkeypatch.setattr(E.httpx, "post", fake_post)
        E.stats(paths, days=7)
        E.send(paths, to="a@b.c", subject="s", text="t")
        assert seen == ["Bearer READ", "Bearer FULL"]

        # No read token → reads fall back to the full one rather than failing.
        store.pop(E.READ_TOKEN_LABEL)
        seen.clear()
        E.stats(paths, days=1)
        assert seen == ["Bearer FULL"]

        # No token at all → a clear error that names the fix.
        store.clear()
        with pytest.raises(E.EdgeNotConfigured) as exc:
            E.stats(paths, days=1)
        assert "edge secrets" in str(exc.value)




class TestSecretsRotation:
    def _run(self, monkeypatch, *, code: int):
        store = {E.TOKEN_LABEL: "FULL", E.READ_TOKEN_LABEL: "OLD-READ"}
        monkeypatch.setattr(E, "_vault_secret", lambda label: store.get(label, ""))
        monkeypatch.setattr(E, "put_secret", lambda label, value: store.__setitem__(label, value))
        uploaded: dict = {}

        def fake_bulk(secrets, paths=None):
            uploaded.update(secrets)
            return code, "" if code == 0 else "network error"

        monkeypatch.setattr(E, "put_worker_secrets", fake_bulk)
        res = runner.invoke(email_app, ["edge", "secrets", "--rotate-read", "--no-telegram"])
        return res, store, uploaded

    def test_a_failed_upload_keeps_the_old_read_token(self, monkeypatch):
        res, store, uploaded = self._run(monkeypatch, code=1)
        assert res.exit_code == 1, res.output
        assert uploaded["EDGE_READ_TOKEN"] != "OLD-READ"  # the new one was attempted
        assert store[E.READ_TOKEN_LABEL] == "OLD-READ"  # ... but never replaced the working one

    def test_a_successful_upload_vaults_the_rotated_token(self, monkeypatch):
        res, store, uploaded = self._run(monkeypatch, code=0)
        assert res.exit_code == 0, res.output
        assert store[E.READ_TOKEN_LABEL] == uploaded["EDGE_READ_TOKEN"] != "OLD-READ"
