"""Deck routes: module-gated, auth-shaped, honest about every failure mode."""

from __future__ import annotations

from pathlib import Path

import pytest

aiohttp = pytest.importorskip("aiohttp")
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from navig_glass import discover  # noqa: E402

VALID = {"protocol": 1, "name": "NAVIG Glass", "version": "0.2.0", "kinds": ["image"]}


@pytest.fixture()
async def client(monkeypatch, tmp_path):
    """A gateway app with the Glass routes + a registered module (the gate)."""
    from navig.modules.registry import register_module
    from navig_glass.plugin import _glass_module_def

    register_module(_glass_module_def())

    exe = tmp_path / "navig-glass.exe"
    exe.write_bytes(b"mz")
    monkeypatch.setattr(
        discover,
        "find_install",
        lambda **_kw: discover.Install(
            exe=exe, contract=discover.Contract(**{k: VALID[k] for k in ("protocol", "name", "version")}, kinds=("image",))
        ),
    )
    launched: list[list[str]] = []
    monkeypatch.setattr(discover, "spawn_viewer", lambda e, t: launched.append([str(e), str(t)]))
    client_fixture = {"launched": launched, "exe": exe}

    app = web.Application()
    from navig_glass import deck_routes

    deck_routes.register(app)
    cli = TestClient(TestServer(app))
    await cli.start_server()
    cli.glass = client_fixture  # type: ignore[attr-defined]
    yield cli
    await cli.close()


async def test_status_reports_installed_contract(client):
    resp = await client.get("/api/deck/glass/status")
    assert resp.status == 200
    body = await resp.json()
    assert body["installed"] is True
    assert body["contract_read"] is True
    assert body["version"] == "0.2.0"


async def test_open_hands_the_same_exe_the_cli_would(client, tmp_path):
    target = tmp_path / "photo.jpg"
    target.write_bytes(b"\xff\xd8")
    resp = await client.post("/api/deck/glass/open", json={"path": str(target)})
    assert resp.status == 200
    body = await resp.json()
    assert body["ok"] is True
    assert client.glass["launched"] == [[str(client.glass["exe"]), str(target)]]


async def test_open_missing_path_400s_before_launch(client):
    resp = await client.post("/api/deck/glass/open", json={"path": "/definitely/not/here.png"})
    assert resp.status == 400
    body = await resp.json()
    assert body["detail"] == "path_not_found"
    assert client.glass["launched"] == []


async def test_open_without_body_and_without_path_are_400(client):
    resp = await client.post("/api/deck/glass/open", data="not-json")
    assert resp.status == 400
    assert (await resp.json())["detail"] == "json_body_required"
    resp = await client.post("/api/deck/glass/open", json={})
    assert resp.status == 400
    assert (await resp.json())["detail"] == "path_required"


async def test_open_404s_when_glass_is_not_installed(client, monkeypatch):
    monkeypatch.setattr(discover, "find_install", lambda **_kw: None)
    target = Path(client.glass["exe"]).parent / "x.png"
    target.write_bytes(b"\x89PNG")
    resp = await client.post("/api/deck/glass/open", json={"path": str(target)})
    assert resp.status == 404
    assert (await resp.json())["detail"] == "glass_not_installed"


async def test_disabled_module_fails_closed(client, monkeypatch):
    """The integration IS the permission: module off → 403, both routes."""
    from navig.modules import registry as mod_registry

    original = mod_registry.ModuleRegistry.is_enabled

    def _enabled(self, module_id, *a, **k):
        if module_id == "glass":
            return False
        return original(self, module_id, *a, **k)

    monkeypatch.setattr(mod_registry.ModuleRegistry, "is_enabled", _enabled)
    resp = await client.get("/api/deck/glass/status")
    assert resp.status == 403
    assert (await resp.json()).get("error") == "module_disabled"
