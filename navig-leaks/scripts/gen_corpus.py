"""Generate a synthetic breach corpus with KNOWN counts and no real credentials.

Every address is under example.com / example.org / example.ru (RFC 2606/6761 reserved)
and every password is a deterministic non-secret string. The generator exists so a
benchmark states "100 000 rows" and the number means something.

    python scripts/gen_corpus.py --rows 100000 --out .dev/bench/corpus
    python scripts/gen_corpus.py --rows 100000 --format sql --out .dev/bench/sql
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

DOMAINS = ("example.com", "example.org", "example.ru", "example.net", "example.co.uk")
FIRST = ("alice", "bob", "carol", "dave", "erin", "frank", "grace", "heidi", "ivan",
         "judy", "ken", "laura", "mallory", "niaj", "olivia", "peggy", "quinn", "rupert",
         "sybil", "trent", "uma", "victor", "wendy", "xavier", "yolanda", "zed")
ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"


def make_rows(count: int, seed: int = 1234):
    rng = random.Random(seed)  # noqa: S311 - seeded so the synthetic corpus is reproducible
    for index in range(count):
        name = FIRST[index % len(FIRST)]
        domain = DOMAINS[(index // len(FIRST)) % len(DOMAINS)]
        email = f"{name}.{index}@{domain}"
        password = "".join(rng.choice(ALPHABET) for _ in range(12))
        yield email, password


def write_corpus(directory: Path, rows: int, chunks: int = 4) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    per_chunk = rows // chunks
    for chunk in range(chunks):
        path = directory / f"combo_part{chunk:02d}.txt"
        start = chunk * per_chunk
        stop = rows if chunk == chunks - 1 else start + per_chunk
        with path.open("w", encoding="utf-8", newline="\n") as fh:
            for email, password in make_rows(stop - start, seed=chunk):
                if chunk:
                    # Suffix keeps identities distinct across chunks while staying
                    # deterministic, so the total row count is exactly `rows`.
                    local, _, domain = email.partition("@")
                    email = f"{local}.c{chunk}@{domain}"
                fh.write(f"{email}:{password}\n")
        paths.append(path)
    return paths


def write_csv(directory: Path, rows: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "accounts.csv"
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("email,password,phone,ip\n")
        for index, (email, password) in enumerate(make_rows(rows)):
            fh.write(f"{email},{password},+1555{index:07d},203.0.113.{index % 250}\n")
    return path


def write_sql(directory: Path, rows: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "dump.sql"
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("CREATE TABLE users (id INT, email VARCHAR(255), password VARCHAR(255));\n")
        batch: list[str] = []
        for index, (email, password) in enumerate(make_rows(rows)):
            batch.append(f"({index},'{email}','{password}')")
            if len(batch) >= 500:
                fh.write("INSERT INTO users (id, email, password) VALUES\n")
                fh.write(",\n".join(batch) + ";\n")
                batch = []
        if batch:
            fh.write("INSERT INTO users (id, email, password) VALUES\n")
            fh.write(",\n".join(batch) + ";\n")
    return path


def write_jsonl(directory: Path, rows: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "records.jsonl"
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for email, password in make_rows(rows):
            fh.write(json.dumps({"email": email, "password": password}) + "\n")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--format", choices=["colon", "csv", "sql", "jsonl"], default="colon")
    parser.add_argument("--chunks", type=int, default=4)
    args = parser.parse_args()

    if args.format == "colon":
        files = write_corpus(args.out, args.rows, args.chunks)
    elif args.format == "csv":
        files = [write_csv(args.out, args.rows)]
    elif args.format == "sql":
        files = [write_sql(args.out, args.rows)]
    else:
        files = [write_jsonl(args.out, args.rows)]

    total = sum(path.stat().st_size for path in files)
    print(json.dumps({"files": [str(p) for p in files], "bytes": total, "rows": args.rows}))


if __name__ == "__main__":
    main()
