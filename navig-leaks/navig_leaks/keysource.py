"""Where the passphrase comes from — never a process argument.

`navig leaks add X --password hunter2` puts the key in the shell history, in `ps`, in the
process list, and in whatever telemetry watches those. There is no flag that accepts a
passphrase as a value; this module is the whole surface.

Order of resolution for UNLOCK (first that answers wins):
  1. `--passphrase-stdin`            — one line from stdin, for scripting
  2. NAVIG_LEAKS_PASSPHRASE env      — documented, discouraged (visible to child processes)
  3. OS keychain / NAVIG Vault       — the normal path
  4. interactive prompt              — only when stdin is a TTY

For INIT there is no stored key yet: stdin, then env, then a prompted passphrase that must
be typed twice, then (if permitted) a generated one written to the key source.
"""

from __future__ import annotations

import getpass
import os
import secrets
import sys
from typing import TYPE_CHECKING

from .errors import KdfError

if TYPE_CHECKING:
    from .container import Container

SERVICE_NAME = "navig-leaks"
KEY_ID = "leaks/db-passphrase"
VAULT_KEY = "leaks/db-passphrase"

MIN_PASSPHRASE_CHARS = 12


# ── OS keychain / NAVIG Vault ──────────────────────────────────────────────


def _vault():
    """NAVIG's own vault when navig is installed, else None. Never a hard dependency."""
    try:
        from navig.vault.core import get_vault  # noqa: PLC0415

        return get_vault()
    except Exception:
        return None


def _keyring():
    try:
        import keyring  # noqa: PLC0415

        backend = keyring.get_keyring()
        name = type(backend).__name__.lower()
        if "fail" in name or "null" in name:
            return None
        return keyring
    except Exception:
        return None


def store_passphrase(passphrase: str, *, target: str | None = None) -> str:
    """Persist the container passphrase in the configured key source. Returns its name."""
    account = target or "default"
    try:
        from navig_sdk.host import navig_available  # noqa: PLC0415

        have_navig = navig_available()
    except Exception:
        have_navig = False

    if have_navig:
        vault = _vault()
        if vault is not None:
            try:
                vault.put(f"{VAULT_KEY}/{account}", passphrase.encode("utf-8"))
                return "navig-vault"
            except Exception:
                pass
    kr = _keyring()
    if kr is not None:
        try:
            kr.set_password(SERVICE_NAME, f"{account}", passphrase)
            return "os-keyring"
        except Exception:
            pass
    raise KdfError(
        "no OS key source is available (no NAVIG Vault, no usable keyring backend). "
        "Pass the passphrase through stdin instead: --passphrase-stdin"
    )


def load_passphrase(*, target: str | None = None) -> str | None:
    account = target or "default"
    vault = _vault()
    if vault is not None:
        try:
            value = vault.get_secret(f"{VAULT_KEY}/{account}")
            if value:
                return str(value)
        except Exception:
            pass
    kr = _keyring()
    if kr is not None:
        try:
            value = kr.get_password(SERVICE_NAME, account)
            if value:
                return value
        except Exception:
            pass
    return None


def forget_passphrase(*, target: str | None = None) -> bool:
    """Remove the stored passphrase. Returns True when something was removed."""
    account = target or "default"
    removed = False
    vault = _vault()
    if vault is not None:
        try:
            vault.delete(f"{VAULT_KEY}/{account}")
            removed = True
        except Exception:
            pass
    kr = _keyring()
    if kr is not None:
        try:
            kr.delete_password(SERVICE_NAME, account)
            removed = True
        except Exception:
            pass
    return removed


# ── resolution ─────────────────────────────────────────────────────────────


def resolve(passphrase_stdin: bool = False, *, policy: str = "os") -> str:
    """Get a passphrase for an existing container."""
    if passphrase_stdin:
        return _read_stdin()

    env = os.environ.get("NAVIG_LEAKS_PASSPHRASE")
    if env and policy in {"env", "os", "stdin"}:
        return env

    if policy in {"os", "keyring"}:
        stored = load_passphrase()
        if stored:
            return stored
    if policy == "stdin":
        return _read_stdin()
    if sys.stdin is not None and sys.stdin.isatty():
        return getpass.getpass("Container passphrase: ")
    raise KdfError(
        "no passphrase available: pass --passphrase-stdin, set NAVIG_LEAKS_PASSPHRASE, "
        "or run `navig leaks unlock` from a terminal"
    )


def resolve_for_init(passphrase_stdin: bool, *, generate: bool = False,
                     store: bool = True) -> tuple[str, str]:
    """Return (passphrase, where_it_came_from)."""
    if passphrase_stdin:
        value = _read_stdin()
    elif generate:
        value = secrets.token_urlsafe(32)
    elif sys.stdin is not None and sys.stdin.isatty():
        value = _prompt_twice()
    else:
        raise KdfError(
            "a new container needs a passphrase: run from a terminal, pass "
            "--passphrase-stdin, or use --generate-passphrase"
        )
    if len(value) < MIN_PASSPHRASE_CHARS:
        raise KdfError(
            f"passphrase must be at least {MIN_PASSPHRASE_CHARS} characters "
            f"(got {len(value)})"
        )
    origin = "stdin" if passphrase_stdin else ("generated" if generate else "prompted")
    if store and generate:
        try:
            origin = f"{origin} → stored in {store_passphrase(value)}"
        except KdfError:
            origin = f"{origin} → NOT stored (no key source); record it now"
    return value, origin


def _read_stdin() -> str:
    line = sys.stdin.readline() if sys.stdin is not None else ""
    value = line.rstrip("\r\n")
    if not value:
        raise KdfError("empty passphrase on stdin")
    return value


def _prompt_twice() -> str:
    first = getpass.getpass("New container passphrase: ")
    second = getpass.getpass("Repeat: ")
    if first != second:
        raise KdfError("passphrases did not match")
    return first


def open_container(path, *, passphrase_stdin: bool = False, policy: str = "os") -> tuple[Container, str]:
    """Open a container and return it with the passphrase used (the caller may need it
    for a backup verification — it is never written anywhere)."""
    from .container import Container  # noqa: PLC0415

    passphrase = resolve(passphrase_stdin, policy=policy)
    container = Container.open(path, passphrase)
    return container, passphrase
