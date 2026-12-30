"""`vault doctor` findings and `vault inject` formats — real temp vault, no value in any report."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig_vault import keyslots
from navig_vault.config_inject import InjectError, dump, load, render
from navig_vault.core import Vault
from navig_vault.doctor import inspect_references
from navig_vault.launch import private_dir, sweep_stale_dirs, write_private
from navig_vault.resolution import ReferenceResolver
from navig_vault.session import SessionStore

TOKEN = "tok-" + "x9" * 12
PLAIN = "sk-proj-" + "P" * 40


@pytest.fixture(scope="module")
def vault(tmp_path_factory):
    keyslots.forget_cached_vmks()
    SessionStore.clear()
    v = Vault(tmp_path_factory.mktemp("vault"))
    v.put("ci/token", json.dumps({"value": TOKEN}).encode())
    v.put("db/creds", json.dumps({"password": "pw-1"}).encode())
    v.put("db/creds", json.dumps({"password": "pw-2"}).encode())
    yield v
    v._store.close()
    keyslots.forget_cached_vmks()
    SessionStore.clear()


def _no_fed(_vault):
    class NotEnrolled:
        def enrolled(self):
            return False

    return NotEnrolled()


def _resolver(vault):
    return ReferenceResolver(vault, actor="vault.doctor", federation=_no_fed)


def _codes(report):
    return {(f.file, f.key, f.code) for f in report.findings}


# ── doctor ──────────────────────────────────────────────────────────────────


def test_doctor_reports_each_state_without_values(vault, tmp_path):
    (tmp_path / ".env").write_text(
        "TOKEN=vault://ci/token\n"
        "MISSING=vault://nope/x\n"
        "BAD=vault://../x\n"
        "OLD=vault://db/creds#password?v=1\n"
        f"OPENAI_API_KEY={PLAIN}\n"
        f"COPY_TOKEN={PLAIN}\n"
        "PORT=3000\n",
        encoding="utf-8",
    )
    report = inspect_references(tmp_path, resolver=_resolver(vault), environ={"TOKEN": "stale"})
    codes = _codes(report)
    assert (".env", "TOKEN", "RESOLVED") in codes
    assert (".env", "TOKEN", "ENV_SHADOW") in codes
    assert (".env", "MISSING", "UNRESOLVED") in codes
    assert (".env", "BAD", "MALFORMED") in codes
    assert (".env", "OLD", "PINNED_OLD") in codes
    assert (".env", "OPENAI_API_KEY", "PLAINTEXT") in codes
    assert (".env", "COPY_TOKEN", "DUPLICATE_PLAINTEXT") in codes
    assert not any(k == "PORT" for _, k, _ in codes)
    assert report.exit_code() == 1
    dumped = json.dumps(report.as_dict())
    assert TOKEN not in dumped and PLAIN not in dumped and "pw-1" not in dumped


def test_doctor_is_clean_and_exit_0_when_everything_resolves(vault, tmp_path):
    (tmp_path / ".env").write_text("TOKEN=vault://ci/token\nPORT=3000\n", encoding="utf-8")
    report = inspect_references(tmp_path, resolver=_resolver(vault), environ={})
    assert report.exit_code() == 0 and report.counts()["resolved"] == 1


def test_doctor_strict_fails_on_warnings(vault, tmp_path):
    (tmp_path / ".env").write_text(f"API_TOKEN={PLAIN}\n", encoding="utf-8")
    report = inspect_references(tmp_path, resolver=_resolver(vault), environ={})
    assert report.exit_code() == 0 and report.exit_code(strict=True) == 1


def test_doctor_flags_structured_refs_and_compose_env_files(vault, tmp_path):
    (tmp_path / ".env").write_text("TOKEN=vault://ci/token\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text("api:\n  key: vault://ci/token\n", encoding="utf-8")
    (tmp_path / "compose.yaml").write_text("services:\n  web:\n    env_file: .env\n", encoding="utf-8")
    report = inspect_references(tmp_path, resolver=_resolver(vault), environ={})
    codes = _codes(report)
    assert ("config.yaml", "api.key", "RESOLVED") in codes
    assert ("config.yaml", "", "NEEDS_LAUNCHER") in codes
    assert ("compose.yaml", "services.web.env_file", "COMPOSE_ENV_FILE") in codes


def test_doctor_reports_local_shadowing_when_enrolled(vault, tmp_path):
    class Enrolled:
        def enrolled(self):
            return True

    (tmp_path / ".env").write_text("TOKEN=vault://ci/token\n", encoding="utf-8")
    r = ReferenceResolver(vault, federation=lambda _v: Enrolled())
    assert (".env", "TOKEN", "LOCAL_SHADOW") in _codes(inspect_references(tmp_path, resolver=r, environ={}))


# ── inject formats ──────────────────────────────────────────────────────────

TEMPLATES = {
    "config.json": '{"db": {"password": "vault://db/creds#password", "port": 5432},'
                   ' "dsn": "postgres://u:${VAULT:ci/token}@h/db", "home": "${HOME}", "list": [1, true, null]}',
    "config.yaml": "db:\n  password: vault://db/creds#password\n  port: 5432\nflags: [a, b]\nwhen: 2026-10-24\n",
    "config.toml": '[db]\npassword = "vault://db/creds#password"\nport = 5432\n[[servers]]\nname = "a"\n'
                   'token = "vault://ci/token"\n[[servers]]\nname = "b"\nratio = 0.5\n',
    "config.ini": "[db]\npassword = vault://db/creds#password\nPort = 5432\n",
    "app.env": "TOKEN=vault://ci/token\nQUOTE=\"it's \\\\ here\"\nPORT=3000\n",
}


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_inject_round_trips_each_format(vault, tmp_path, name):
    path = tmp_path / name
    path.write_text(TEMPLATES[name], encoding="utf-8")
    text, fmt, n = render(path, ReferenceResolver(vault, federation=_no_fed))
    assert n >= 1
    data = load(text, fmt)
    flat = json.dumps(data, default=str)
    assert "vault://" not in flat and "${VAULT:" not in flat
    assert "pw-2" in flat or TOKEN in flat
    if fmt == "json":
        assert data["home"] == "${HOME}", "ordinary placeholders pass through"
        assert data["dsn"] == f"postgres://u:{TOKEN}@h/db"


def test_inject_rejects_multi_document_yaml_and_custom_tags():
    with pytest.raises(InjectError):
        load("a: 1\n---\nb: 2\n", "yaml")
    with pytest.raises(InjectError):
        load("a: !!python/object:os.system x\n", "yaml")


def test_inject_rejects_output_that_would_not_round_trip():
    with pytest.raises(InjectError):
        dump({"s": {"k": " padded "}}, "ini")


def test_env_template_with_env_interpolation_is_refused(tmp_path):
    with pytest.raises(InjectError):
        load("A=${HOME}/x\n", "env")


# ── private files ───────────────────────────────────────────────────────────


def test_private_files_are_exclusive_and_cleaned_up(tmp_path):
    with private_dir("navig-inject-") as d:
        f = d / "config.yaml"
        write_private(f, "secret: x\n")
        with pytest.raises(FileExistsError):
            write_private(f, "again")
        kept = Path(d)
    assert not kept.exists()


def test_a_dead_owners_directory_is_swept(tmp_path):
    stale = tmp_path / "navig-run-abc"
    stale.mkdir()
    (stale / ".owner").write_text("999999999", encoding="ascii")
    (stale / "token").write_text("x", encoding="utf-8")
    foreign = tmp_path / "navig-run-nomarker"
    foreign.mkdir()
    assert sweep_stale_dirs(str(tmp_path)) == 1
    assert not stale.exists() and foreign.exists()


def test_a_secret_pasted_in_many_places_names_only_a_few(vault, tmp_path):
    # Every place gets its own finding; naming all N places in each of N findings
    # grew as N² (57 copies made 3.4 MB of text in the Vault screen).
    for i in range(12):
        (tmp_path / f"svc{i}.env").write_text(f"DB_PASSWORD={PLAIN}\n", encoding="utf-8")
    report = inspect_references(tmp_path, resolver=_resolver(vault), environ={})
    dups = [f for f in report.findings if f.code == "DUPLICATE_PLAINTEXT"]
    assert len(dups) == 12
    for f in dups:
        assert "appears in 12 places" in f.message
        assert f.message.endswith(", and 9 more)")
        assert f.message.count(".env:DB_PASSWORD") == 3


def test_locale_labels_are_not_reported_as_plaintext(vault, tmp_path):
    (tmp_path / "locales").mkdir()
    for lang in ("en", "fr"):
        (tmp_path / "locales" / f"{lang}.json").write_text(
            json.dumps({"auth": {"hidePassword": "Hide password", "showPassword": "Show password"}}),
            encoding="utf-8")
    report = inspect_references(tmp_path, resolver=_resolver(vault), environ={})
    assert not [f for f in report.findings if f.code in ("PLAINTEXT", "DUPLICATE_PLAINTEXT")]
