"""Container: encryption at rest, fail-closed keys, rekey, backup, unsafe destinations."""

from __future__ import annotations

from pathlib import Path

import pytest

from navig_leaks import paths
from navig_leaks.container import Container
from navig_leaks.errors import ContainerError, IntegrityError, KdfError, UnsafePath

SQLITE_MAGIC = b"SQLite format 3\x00"


def test_created_container_is_encrypted_at_rest(tmp_path: Path, passphrase: str, isolated_home):
    path = tmp_path / "leaks.csdb"
    container = Container.create(path, passphrase)
    container.con.execute("INSERT INTO meta(key, value) VALUES ('probe', x'00')")
    container.con.commit()
    container.close()

    raw = path.read_bytes()
    assert not raw.startswith(SQLITE_MAGIC), "the file must not be a readable SQLite database"
    assert b"SQLite format 3" not in raw[:4096]
    assert not paths.live_sidecars(path), "a clean close must leave no -wal/-shm/-journal"


def test_wrong_passphrase_fails_closed(tmp_path: Path, passphrase: str, isolated_home):
    path = tmp_path / "leaks.csdb"
    Container.create(path, passphrase).close()
    with pytest.raises(KdfError):
        Container.open(path, "not-the-passphrase")


def test_plaintext_sqlite_is_refused(tmp_path: Path, isolated_home):
    import sqlite3

    path = tmp_path / "plain.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    with pytest.raises(IntegrityError):
        Container.open(path, "anything")
    assert path.read_bytes().startswith(SQLITE_MAGIC)


def test_passphrase_with_quotes_round_trips(tmp_path: Path, isolated_home):
    path = tmp_path / "quotes.csdb"
    tricky = "pa'ss\"word\\with:odd chars"
    Container.create(path, tricky).close()
    container = Container.open(path, tricky)
    try:
        assert container.counts()["records"] == 0
    finally:
        container.close()


def test_rekey_changes_the_key_and_proves_it(tmp_path: Path, passphrase: str, isolated_home):
    path = tmp_path / "leaks.csdb"
    container = Container.create(path, passphrase)
    container.con.execute("INSERT INTO sources(content_digest, original_location) VALUES (x'01','a')")
    container.con.commit()
    container.rekey("a-completely-new-passphrase")
    container.close()

    with pytest.raises(KdfError):
        Container.open(path, passphrase)
    reopened = Container.open(path, "a-completely-new-passphrase")
    try:
        assert reopened.counts()["sources"] == 1, "rekey must preserve the data"
    finally:
        reopened.close()


def test_rekey_rejects_a_weak_passphrase(tmp_path: Path, passphrase: str, isolated_home):
    path = tmp_path / "leaks.csdb"
    container = Container.create(path, passphrase)
    try:
        with pytest.raises(KdfError):
            container.rekey("short")
        with pytest.raises(KdfError):
            container.rekey("")
    finally:
        container.close()


def test_backup_is_encrypted_and_verified(tmp_path: Path, passphrase: str, isolated_home):
    path = tmp_path / "leaks.csdb"
    container = Container.create(path, passphrase)
    container.con.execute("INSERT INTO sources(content_digest, original_location) VALUES (x'02','b')")
    container.con.commit()
    copy = container.backup(tmp_path / "copy.csdb", passphrase=passphrase)
    container.close()

    assert not copy.read_bytes().startswith(SQLITE_MAGIC)
    reopened = Container.open(copy, passphrase)
    try:
        assert reopened.counts()["sources"] == 1
    finally:
        reopened.close()


def test_backup_refuses_a_live_sidecar(tmp_path: Path, passphrase: str, isolated_home):
    path = tmp_path / "leaks.csdb"
    container = Container.create(path, passphrase)
    sidecar = Path(str(path) + "-wal")
    sidecar.write_bytes(b"not empty")
    try:
        with pytest.raises(IntegrityError):
            container.backup(tmp_path / "copy.csdb", passphrase=passphrase)
    finally:
        sidecar.unlink(missing_ok=True)
        container.close()


def test_integrity_report_catches_a_missing_table(tmp_path: Path, passphrase: str, isolated_home):
    path = tmp_path / "leaks.csdb"
    container = Container.create(path, passphrase)
    try:
        assert container.integrity_report()["ok"] is True
        container.con.execute("DROP TABLE attributes")
        container.con.commit()
        report = container.integrity_report()
        assert report["ok"] is False
        failed = {check["check"] for check in report["checks"] if not check["ok"]}
        assert "schema" in failed
    finally:
        container.close()


@pytest.mark.parametrize(
    "destination",
    [
        "public/leaks.csdb",
        "static/data/leaks.csdb",
        "wwwroot/leaks.csdb",
        "dist/leaks.csdb",
    ],
)
def test_init_refuses_a_web_root(destination: str, tmp_path: Path, passphrase: str, isolated_home):
    target = tmp_path / destination
    assert paths.unsafe_destination_reason(target)
    with pytest.raises(UnsafePath):
        Container.create(target, passphrase)
    assert not target.exists()


def test_init_refuses_a_reserved_device_name(tmp_path: Path, passphrase: str, isolated_home):
    with pytest.raises(UnsafePath):
        Container.create(tmp_path / "nul.csdb", passphrase)


def test_existing_container_is_not_replaced_without_force(tmp_path: Path, passphrase: str, isolated_home):
    path = tmp_path / "leaks.csdb"
    Container.create(path, passphrase).close()
    with pytest.raises(ContainerError):
        Container.create(path, passphrase)
    Container.create(path, passphrase, replace=True).close()


def test_argon2id_mode_uses_a_sidecar_and_opens(tmp_path: Path, passphrase: str, isolated_home):
    path = tmp_path / "argon.csdb"
    container = Container.create(path, passphrase, kdf="argon2id")
    container.close()
    sidecar = paths.kdf_sidecar(path)
    assert sidecar.is_file(), "Argon2id needs the salt outside the container"
    payload = sidecar.read_text("utf-8")
    assert "salt" in payload and passphrase not in payload

    reopened = Container.open(path, passphrase)
    try:
        assert reopened.kdf == "argon2id"
    finally:
        reopened.close()
    with pytest.raises(KdfError):
        Container.open(path, "wrong")


def test_search_key_lives_in_the_container_not_in_the_file(tmp_path: Path, passphrase: str, isolated_home):
    path = tmp_path / "leaks.csdb"
    container = Container.create(path, passphrase)
    key = container.search_key
    assert len(key) == 32
    container.close()
    assert key not in path.read_bytes()


def _filled(path: Path, passphrase: str, **kw) -> Container:
    container = Container.create(path, passphrase, **kw)
    container.con.execute("INSERT INTO sources(content_digest, original_location) VALUES (x'03','c')")
    return container


def _sources(path: Path, passphrase: str) -> int:
    container = Container.open(path, passphrase)
    try:
        return container.counts()["sources"]
    finally:
        container.close()


@pytest.mark.parametrize("kdf", ["pbkdf2", "argon2id"])
def test_a_failed_backup_keeps_the_previous_one(tmp_path, passphrase, isolated_home, monkeypatch, kdf):
    dest = tmp_path / "copy.csdb"
    container = _filled(tmp_path / "leaks.csdb", passphrase, kdf=kdf)
    try:
        container.backup(dest, passphrase=passphrase)
        with pytest.raises(UnsafePath):
            container.backup(dest, passphrase=passphrase)
        with pytest.raises(UnsafePath):
            container.backup(container.path, passphrase=passphrase, force=True)
        with monkeypatch.context() as patch:
            patch.setattr(Container, "counts", lambda self: {"records": id(self)})
            with pytest.raises(IntegrityError):
                container.backup(dest, passphrase=passphrase, force=True)
        assert _sources(dest, passphrase) == 1
        assert not [p for p in tmp_path.iterdir() if ".partial" in p.name]
        container.con.execute("INSERT INTO sources(content_digest, original_location) VALUES (x'04','d')")
        container.backup(dest, passphrase=passphrase, force=True)
        assert _sources(dest, passphrase) == 2
    finally:
        container.close()


def test_a_rekey_cut_short_does_not_lock_the_container(tmp_path, passphrase, isolated_home, monkeypatch):
    from navig_leaks import container as module

    path = tmp_path / "leaks.csdb"
    container = _filled(path, passphrase, kdf=module.KDF_ARGON2ID)

    def crash(*_a):
        raise OSError("power cut")

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "replace", crash)
        with pytest.raises(OSError):
            container.rekey("a-completely-new-passphrase")
    container.close()
    with pytest.raises(KdfError):
        Container.open(path, "neither-of-the-two")
    assert _sources(path, "a-completely-new-passphrase") == 1
    assert not list(tmp_path.glob("*.new"))
    assert _sources(path, "a-completely-new-passphrase") == 1


def test_a_failed_migration_leaves_no_half_schema(monkeypatch):
    from navig_leaks import schema
    from navig_leaks.container import DB_ERRORS, sqlcipher

    con = sqlcipher.connect(":memory:", isolation_level=None)
    schema.apply_migrations(con, now="now")
    monkeypatch.setitem(schema.MIGRATIONS, 3, ("x", "CREATE TABLE half(a); CREATE TABLE half(a);"))
    monkeypatch.setattr(schema, "SCHEMA_VERSION", 3)
    with pytest.raises(DB_ERRORS):
        schema.apply_migrations(con, now="now")
    assert not con.execute("SELECT 1 FROM sqlite_master WHERE name='half'").fetchall()
    assert schema.schema_version(con) == 2
