"""Fixtures: a synthetic golden corpus with KNOWN, NON-REAL credentials.

Every address is under `example.com`/`example.org` (RFC 2606 reserved) and every password
is a fixed nonsense string. Nothing here is a real credential and nothing here was taken
from a real breach — the corpus exists to assert exact counts, so a dedupe or
provenance bug fails a test instead of hiding in a plausible-looking answer.
"""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PASSPHRASE = "correct-horse-battery-staple-42"

# Counts the tests assert against. Keep in sync with build_corpus() below.
EXPECTED = {
    "combo_utf8_lines": 6,
    "account_rows": 4,
    "duplicate_of_first": "alice@example.com",
}


def build_corpus(root: Path) -> Path:
    """Write the golden corpus and return its directory."""
    root.mkdir(parents=True, exist_ok=True)

    # 1. Plain UTF-8 combolist — the universal shape.
    (root / "combo_utf8.txt").write_text(
        "alice@example.com:Passw0rd!alpha\n"
        "bob@example.com:hunter2bravo\n"
        "carol@example.com:Zulu9charlie\n"
        "dave@example.com:delta4foxtrot\n"
        "erin@example.com:echo11golf\n"
        "frank@example.com:foxtrot7hotel\n",
        encoding="utf-8",
    )

    # 2. CP1251 Cyrillic combolist — decodes wrongly as UTF-8, which is the point.
    cyrillic = (
        "иван@example.ru:Пароль1\n"
        "ольга@example.ru:Пароль2\n"
        "сергей@example.ru:Пароль3\n"
    )
    (root / "combo_cp1251.txt").write_bytes(cyrillic.encode("cp1251"))

    # 3. CSV with synonym headers (the legacy mapping, exercised end to end).
    (root / "accounts.csv").write_text(
        "E-Mail Address,Login,Pass,Website\n"
        "grace@example.org,glgrace,oscar1papa,shop.example.org\n"
        "heidi@example.org,hkheidi,quebec2,mail.example.org\n"
        "ivan@example.org,ipivan,romeo3sierra,forum.example.org\n"
        "judy@example.org,judyjuliet,tango4,shop.example.org\n",
        encoding="utf-8",
    )

    # 4. TSV, no header — positional parse.
    (root / "positions.tsv").write_text(
        "ken@example.net\tkilo5uniform\n"
        "laura@example.net\tlima6victor\n",
        encoding="utf-8",
    )

    # 5. JSONL account records with extra data classes.
    records = [
        {"email": "mallory@example.com", "password": "mike7whiskey",
         "phone": "+15550000001", "ip": "203.0.113.10"},
        {"email": "niaj@example.com", "password": "november8xray",
         "phone": "+15550000002", "iban": "GB00TEST00000000000000"},
        {"email": "olivia@example.com", "password": "oscar9yankee",
         "passport": "000000001", "dob": "1990-01-01"},
    ]
    (root / "records.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8"
    )

    # 6. SQL dump with an INSERT and a column list.
    (root / "dump.sql").write_text(
        "-- synthetic dump\n"
        "CREATE TABLE users (id INT, email VARCHAR(255), password VARCHAR(255));\n"
        "INSERT INTO users (id, email, password) VALUES\n"
        "(1,'peggy@example.com','papa10zulu'),\n"
        "(2,'quinn@example.com','quebec11alpha'),\n"
        "(3,'rupert@example.com','romeo12bravo');\n",
        encoding="utf-8",
    )

    # 7. Stealer-log block format.
    (root / "stealer.txt").write_text(
        "SOFT: Chrome\n"
        "URL: https://shop.example.org/login\n"
        "USERNAME: sybil@example.org\n"
        "PASSWORD: sierra13charlie\n"
        "\n"
        "SOFT: Firefox\n"
        "URL: https://mail.example.org/\n"
        "USERNAME: trent@example.org\n"
        "PASSWORD: tango14delta\n",
        encoding="utf-8",
    )

    # 8. Hash dump — md5-shaped values, no plaintext password anywhere.
    (root / "hashes.txt").write_text(
        "uma@example.com:5f4dcc3b5aa765d61d8327deb882cf99\n"
        "victor@example.com:e10adc3949ba59abbe56e057f20f883e\n",
        encoding="utf-8",
    )

    # 9. Malformed lines: must be rejected, never invented into records.
    (root / "malformed.txt").write_text(
        "just some prose about nothing\n"
        '{"broken json": \n'
        "   \n"
        "::::\n"
        + ("a" * 5000)
        + "\n",
        encoding="utf-8",
    )

    # 10. Empty file: skipped, not failed.
    (root / "empty.txt").write_text("", encoding="utf-8")

    # 11. Duplicate occurrences across two sources — the occurrences table must keep both.
    (root / "repeat_export.csv").write_text(
        "email,password\n"
        "alice@example.com,Passw0rd!alpha\n"
        "zed@example.com,wakefield15echo\n",
        encoding="utf-8",
    )

    # 12. Archive with two members, one of them a duplicate of an existing address.
    with zipfile.ZipFile(root / "bundle.zip", "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("inner/one.txt", "yolanda@example.com:yankee16foxtrot\n")
        zf.writestr("inner/two.txt", "alice@example.com:Passw0rd!alpha\n")
        zf.writestr("inner/readme.md", "# not a credential file, but importable text\n")

    return root


@pytest.fixture()
def corpus(tmp_path: Path) -> Path:
    return build_corpus(tmp_path / "corpus")


@pytest.fixture()
def passphrase() -> str:
    return PASSPHRASE


@pytest.fixture()
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No test may read or write the operator's real ~/.navig or OS keyring."""
    home = tmp_path / "home"
    (home / "leaks").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NAVIG_HOME", str(home))
    monkeypatch.setenv("NAVIG_LEAKS_CONFIG", str(home / "leaks" / "config.toml"))
    monkeypatch.delenv("NAVIG_LEAKS_DB", raising=False)
    monkeypatch.setenv("NAVIG_LEAKS_PASSPHRASE", PASSPHRASE)
    return home


@pytest.fixture()
def empty_container(tmp_path: Path, passphrase: str, isolated_home: Path):
    from navig_leaks.container import Container

    path = tmp_path / "leaks.csdb"
    container = Container.create(path, passphrase)
    try:
        yield container
    finally:
        container.close()


@pytest.fixture(scope="module")
def ingested(tmp_path_factory: pytest.TempPathFactory):
    """One container with the golden corpus imported, shared by read-only tests."""
    import os

    from navig_leaks.container import Container
    from navig_leaks.ingest import IngestOptions, run_ingest

    base = tmp_path_factory.mktemp("ingested")
    os.environ.setdefault("NAVIG_LEAKS_PASSPHRASE", PASSPHRASE)
    corpus = build_corpus(base / "corpus")
    path = base / "leaks.csdb"
    container = Container.create(path, PASSPHRASE)
    report = run_ingest(container, [corpus], IngestOptions(batch_size=50))
    container.close()
    return {"path": path, "report": report, "corpus": corpus, "passphrase": PASSPHRASE}


@pytest.fixture()
def opened(ingested):
    from navig_leaks.container import Container

    container = Container.open(ingested["path"], PASSPHRASE)
    try:
        yield container
    finally:
        container.close()

