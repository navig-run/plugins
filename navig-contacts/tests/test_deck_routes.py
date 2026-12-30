"""The contact-browsing deck routes, driven over real HTTP."""

from __future__ import annotations

import asyncio
import types

import pytest
from conftest import write_vcf

aiohttp = pytest.importorskip("aiohttp")
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from navig_contacts import deck_routes, plugin  # noqa: E402
from navig_contacts.engine import db as db_mod  # noqa: E402
from navig_contacts.engine.vcf_import import import_vcf  # noqa: E402


@pytest.fixture()
def no_gate(monkeypatch):
    """Stand in for core's module gate, recording which module it guarded."""
    seen: list[str] = []

    def requires_module(module_id):
        seen.append(module_id)
        return lambda handler: handler

    fake = types.ModuleType("navig.modules.gate")
    fake.requires_module = requires_module
    monkeypatch.setitem(__import__("sys").modules, "navig.modules.gate", fake)
    return seen


def _call(method_path: str):
    async def go():
        app = web.Application()
        deck_routes.register(app)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get(method_path)
            return resp.status, await resp.json()

    return asyncio.run(go())


def _fill(book, tmp_path):
    with db_mod.get_db() as conn:
        import_vcf(write_vcf(tmp_path / "a.vcf", [
            "FN:Anna Petrova\nN:Petrova;Anna;;;\nTEL:+33678488684",
            "FN:Clara Email\nN:Email;Clara;;;\nEMAIL:clara@example.org",
        ]), conn, "s1")


def test_routes_are_gated_on_the_contacts_module(book, no_gate):
    _call("/api/deck/contacts/stats")
    assert set(no_gate) == {"contacts"}


def test_people_stats_and_detail(book, tmp_path, no_gate):
    _fill(book, tmp_path)
    status, body = _call("/api/deck/contacts/people?tier=verified")
    assert status == 200 and body["data"]["total"] == 1
    assert body["data"]["items"][0]["alias"] == "p:33678488684"

    status, body = _call("/api/deck/contacts/stats?book=global")
    assert status == 200 and body["data"]["tiers"] == {"verified": 1, "email": 1}

    status, body = _call("/api/deck/contacts/people/p:33678488684")
    assert status == 200 and body["data"]["contact"]["display_name"] == "Anna Petrova"


def test_errors_are_shaped(book, tmp_path, no_gate):
    _fill(book, tmp_path)
    assert _call("/api/deck/contacts/people?tier=bogus")[0] == 400
    assert _call("/api/deck/contacts/people/nobody")[0] == 404
    status, body = _call("/api/deck/contacts/stats?book=no-such-space")
    assert status == 404 and body["code"] == "book_not_found"


def test_a_missing_global_book_is_404_not_created(tmp_path, monkeypatch, no_gate):
    path = tmp_path / "contacts.db"
    monkeypatch.setattr(db_mod, "global_book_path", lambda: path)
    assert _call("/api/deck/contacts/people")[0] == 404
    assert not path.exists()


def test_plugin_mounts_the_routes_from_the_gateway_hook(book, no_gate):
    app = web.Application()
    plugin._register_deck_routes(types.SimpleNamespace(context={"app": app}))
    paths = {r.resource.canonical for r in app.router.routes()}
    assert "/api/deck/contacts/people/{alias}" in paths
