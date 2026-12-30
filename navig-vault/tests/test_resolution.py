"""Secret Resolution engine: one lookup, coded failures, one pass, no cache beyond an operation.

Real temp vaults only (never the operator's); federation runs against a real
``Authority`` over the in-process transport, as ``test_federation.py`` does.
"""

from __future__ import annotations

import json

import pytest

from navig_vault import keyslots
from navig_vault.core import Vault
from navig_vault.federation.authority import Authority
from navig_vault.federation.client import AuthorityUnavailable, FederationClient
from navig_vault.resolution import (
    ReferenceResolver,
    ResolutionError,
    find_references,
    has_references,
    resolve_reference,
)
from navig_vault.session import SessionStore

SECRET = "sk-test-0123456789abcdef"


@pytest.fixture(autouse=True)
def _clean():
    keyslots.forget_cached_vmks()
    SessionStore.clear()
    yield
    keyslots.forget_cached_vmks()
    SessionStore.clear()


@pytest.fixture
def vault(tmp_path):
    v = Vault(tmp_path / "local")
    yield v
    v._store.close()


def _put(v: Vault, label: str, value: str | dict) -> None:
    payload = value if isinstance(value, dict) else {"value": value}
    v.put(label, json.dumps(payload).encode())


class Clock:
    t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def world(tmp_path):
    """An authority holding ``ci/token`` and a device vault enrolled with it."""
    clock = Clock()
    av = Vault(tmp_path / "authority")
    _put(av, "ci/token", "authority-token-value")
    _put(av, "ci/other", "other-value")
    authority = Authority(av, clock=clock)
    state = {"up": True}

    def net(method, path, body, headers):
        if not state["up"]:
            raise AuthorityUnavailable("vault authority unreachable (ConnectionRefusedError)")
        return authority.handle(method, path, headers, body, relayed=False)

    device = Vault(tmp_path / "device")
    fed = FederationClient(device, transport=net, clock=clock)
    fed.join("http://authority.test", authority.create_enrollment("dev-box"))
    yield device, fed, authority, state, clock
    av._store.close()
    device._store.close()


# ── locating references ─────────────────────────────────────────────────────


def test_find_references_whole_value_and_embedded_tokens():
    assert [f.kind for f in find_references("vault://openai/api_key")] == ["exact"]
    found = find_references("postgres://app:${VAULT:db/pw}@h/${BLACKBOX:db/name}")
    assert [f.ref.label for f in found] == ["db/pw", "db/name"]
    assert find_references("${HOME}/x ${PORT}") == [], "ordinary placeholders are not vault tokens"
    assert find_references("${VAULT:x}", embedded=False) == [], "single-quoted text is literal"


def test_malformed_references_are_returned_not_dropped():
    bad = find_references("vault://../escape")
    assert bad and bad[0].error
    assert find_references("${VAULT:}")[0].error


def test_has_references_is_a_cheap_negative():
    assert not has_references("PORT=3000")
    assert has_references(" vault://a/b")
    assert has_references("x ${CRED:openai}")


# ── resolving ───────────────────────────────────────────────────────────────


def test_local_label_field_and_version(vault):
    _put(vault, "db/creds", {"user": "app", "password": "v1-pass"})
    _put(vault, "db/creds", {"user": "app", "password": "v2-pass"})
    assert resolve_reference(vault, "vault://db/creds#password").value == "v2-pass"
    old = resolve_reference(vault, "vault://db/creds#password?v=1")
    assert old.value == "v1-pass" and old.version == 1 and old.source == "local"


def test_provider_field_falls_back_to_the_provider_credential(vault):
    _put(vault, "openai", {"api_key": SECRET})
    got = resolve_reference(vault, "vault://openai/api_key")
    assert got.value == SECRET and got.label == "openai"


def test_a_missing_reference_is_unresolved_and_names_no_value(vault):
    with pytest.raises(ResolutionError) as ei:
        resolve_reference(vault, "vault://nothing/here")
    assert ei.value.code == "UNRESOLVED" and "vault://nothing/here" in str(ei.value)


def test_a_missing_field_is_unresolved(vault):
    _put(vault, "db/creds", {"user": "app"})
    with pytest.raises(ResolutionError) as ei:
        resolve_reference(vault, "vault://db/creds#password")
    assert ei.value.code == "UNRESOLVED"


def test_a_malformed_reference_is_malformed(vault):
    with pytest.raises(ResolutionError) as ei:
        resolve_reference(vault, "vault://a/b?v=zero")
    assert ei.value.code == "MALFORMED"


def test_repr_and_errors_never_carry_the_value(vault):
    _put(vault, "ci/token", SECRET)
    got = resolve_reference(vault, "vault://ci/token")
    assert SECRET not in repr(got) and SECRET not in json.dumps(got.meta())


# ── one operation ───────────────────────────────────────────────────────────


def test_each_distinct_reference_is_read_once(vault, monkeypatch):
    _put(vault, "ci/token", SECRET)
    calls = []
    real = vault.get_bytes
    monkeypatch.setattr(vault, "get_bytes", lambda *a, **k: calls.append(a) or real(*a, **k))
    r = ReferenceResolver(vault)
    for _ in range(3):
        assert r.resolve("vault://ci/token").value == SECRET
    assert len(calls) == 1


def test_resolve_all_reports_every_failure(vault):
    _put(vault, "ci/token", SECRET)
    errors = ReferenceResolver(vault).resolve_all(["vault://ci/token", "vault://a/x", "vault://b/y", "vault://a/x"])
    assert sorted(e.ref for e in errors) == ["vault://a/x", "vault://b/y"]


def test_substitution_is_one_pass_so_nothing_can_cycle(vault):
    _put(vault, "loop/a", "${VAULT:loop/a} vault://loop/a")
    r = ReferenceResolver(vault)
    assert r.substitute("x=${VAULT:loop/a}") == "x=${VAULT:loop/a} vault://loop/a"


def test_no_reference_never_opens_the_vault():
    class Boom:
        def __getattr__(self, name):
            raise AssertionError("the vault was touched")

    r = ReferenceResolver(Boom())
    assert r.substitute("plain value ${HOME}") == "plain value ${HOME}"


def test_reads_are_audited_under_the_actor(vault):
    _put(vault, "ci/token", SECRET)
    ReferenceResolver(vault, actor="vault.run").resolve("vault://ci/token")
    rows = vault._store.get_audit(vault._store.get("ci/token").id)
    assert any(r["action"] == "accessed" and r["actor"] == "vault.run" for r in rows)
    assert all(SECRET not in (r["detail"] or "") for r in rows)


def test_a_locked_vault_is_vault_locked(vault, monkeypatch):
    from navig_vault.keyslots import VaultLocked

    _put(vault, "ci/token", SECRET)

    def locked(*_a, **_k):
        raise VaultLocked("locked")

    monkeypatch.setattr(vault, "get_secret", locked)
    with pytest.raises(ResolutionError) as ei:
        ReferenceResolver(vault).resolve("vault://ci/token")
    assert ei.value.code == "VAULT_LOCKED"


# ── federation ──────────────────────────────────────────────────────────────


def _fed(fed):
    return lambda _vault: fed


def test_an_enrolled_device_resolves_a_granted_label_from_the_authority(world):
    device, fed, authority, _, _ = world
    authority.grant(fed.credentials()["device_id"], "ci/token")
    got = resolve_reference(device, "vault://ci/token", federation=_fed(fed))
    assert got.value == "authority-token-value" and got.source == "authority"


def test_no_grant_is_access_denied_and_never_a_local_fallback(world):
    device, fed, _, _, _ = world
    with pytest.raises(ResolutionError) as ei:
        resolve_reference(device, "vault://ci/other", federation=_fed(fed))
    assert ei.value.code == "ACCESS_DENIED"


def test_a_revoked_device_is_access_denied(world):
    device, fed, authority, _, _ = world
    authority.grant(fed.credentials()["device_id"], "ci/token")
    authority.revoke_device(fed.credentials()["device_id"])
    with pytest.raises(ResolutionError) as ei:
        resolve_reference(device, "vault://ci/token", federation=_fed(fed))
    assert ei.value.code == "ACCESS_DENIED"


def test_authority_down_uses_the_cache_then_reports_expiry(world):
    device, fed, authority, state, clock = world
    authority.grant(fed.credentials()["device_id"], "ci/token", cache_ttl_s=600)
    assert resolve_reference(device, "vault://ci/token", federation=_fed(fed)).source == "authority"
    state["up"] = False
    cached = resolve_reference(device, "vault://ci/token", federation=_fed(fed))
    assert cached.source == "cache" and cached.value == "authority-token-value"
    clock.t += 601
    with pytest.raises(ResolutionError) as ei:
        resolve_reference(device, "vault://ci/token", federation=_fed(fed))
    assert ei.value.code == "CACHE_EXPIRED"


def test_authority_down_with_nothing_cached_is_unavailable(world):
    device, fed, _, state, _ = world
    state["up"] = False
    with pytest.raises(ResolutionError) as ei:
        resolve_reference(device, "vault://ci/token", federation=_fed(fed))
    assert ei.value.code == "AUTHORITY_UNAVAILABLE"


def test_a_local_copy_wins_over_the_authority(world):
    device, fed, authority, _, _ = world
    authority.grant(fed.credentials()["device_id"], "ci/token")
    _put(device, "ci/token", "local-copy")
    got = resolve_reference(device, "vault://ci/token", federation=_fed(fed))
    assert got.value == "local-copy" and got.source == "local"
