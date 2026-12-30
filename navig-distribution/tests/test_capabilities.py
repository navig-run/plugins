"""The outreach probe must report readiness, not just the enabled flag."""

from __future__ import annotations

import json

import navig_distribution.capabilities as caps


class _FakeOutreach:
    """The two calls the probe makes: where the registry is, and whether credentials resolve."""

    def __init__(self, path, creds: dict | None = None) -> None:
        self._path = path
        self._creds = creds or {}

    def config_path(self):
        return self._path

    def resolve_credentials(self, row):
        return {"source": self._creds.get(str(row.get("name")), "account")}


def _registry(tmp_path, rows):
    path = tmp_path / "telegram.json"
    path.write_text(json.dumps({"accounts": rows}), encoding="utf-8")
    return path


# ── readiness ────────────────────────────────────────────────────────────────


def test_enabled_account_with_credentials_and_a_session_is_connected(tmp_path):
    session = tmp_path / "a.session"
    session.write_text("", encoding="utf-8")
    outreach = _FakeOutreach(_registry(tmp_path, [{"name": "serial"}]))
    state, reason, next_step = caps._row_state(
        outreach, {"name": "serial", "enabled": True, "session_path": str(session)}
    )
    assert state == "connected"
    assert reason == ""
    assert next_step == "navig distribution telegram status"


def test_a_missing_session_file_is_not_connected(tmp_path):
    """Regression: ``enabled: true`` alone used to be reported as "connected"."""
    gone = str(tmp_path / "gone.session")
    outreach = _FakeOutreach(_registry(tmp_path, [{"name": "serial"}]))
    state, reason, next_step = caps._row_state(
        outreach, {"name": "serial", "enabled": True, "session_path": gone}
    )
    assert state == "missing"
    assert "session file is not on disk" in reason
    assert "--session-path" in next_step


def test_no_session_path_falls_back_to_the_vault_session(monkeypatch):
    monkeypatch.setattr(caps, "_vault_session_present", lambda: True)
    outreach = _FakeOutreach("/nonexistent")
    state, reason, _ = caps._row_state(outreach, {"name": "ensinova", "session_path": ""})
    assert state == "connected"
    assert reason == ""


def test_no_session_path_and_no_vault_session_is_missing(monkeypatch):
    monkeypatch.setattr(caps, "_vault_session_present", lambda: False)
    outreach = _FakeOutreach("/nonexistent")
    state, reason, next_step = caps._row_state(outreach, {"name": "ensinova", "session_path": ""})
    assert state == "missing"
    assert "vault session is not logged in" in reason
    assert next_step == "navig telegram login"


def test_a_disabled_account_names_the_enable_command():
    outreach = _FakeOutreach("/nonexistent")
    state, reason, next_step = caps._row_state(outreach, {"name": "review", "enabled": False})
    assert state == "missing"
    assert reason == "disabled in the registry"
    assert next_step.endswith("--enable review")


def test_missing_credentials_names_the_add_command():
    outreach = _FakeOutreach("/nonexistent", creds={"serial": None})
    state, reason, next_step = caps._row_state(outreach, {"name": "serial", "session_path": ""})
    assert state == "missing"
    assert "no api_id/api_hash" in reason
    assert next_step.startswith("navig distribution telegram accounts --add serial")


# ── the registry, read without side effects ─────────────────────────────────


def test_the_registry_is_read_without_being_created(tmp_path):
    target = tmp_path / "telegram.json"
    rows, note = caps._read_registry(_FakeOutreach(target))
    assert rows == []
    assert note == ""
    assert not target.exists(), "a probe must never create the registry"


def test_a_corrupt_registry_is_a_note_not_a_crash(tmp_path):
    target = tmp_path / "telegram.json"
    target.write_text("{not json", encoding="utf-8")
    rows, note = caps._read_registry(_FakeOutreach(target))
    assert rows == []
    assert "could not be read" in note


# ── probe() ──────────────────────────────────────────────────────────────────


def test_probe_names_every_account_that_cannot_post(tmp_path, monkeypatch):
    import navig_distribution.telegram_outreach as real

    ready = tmp_path / "ready.session"
    ready.write_text("", encoding="utf-8")
    target = _registry(tmp_path, [
        {"name": "ready", "enabled": True, "session_path": str(ready)},
        {"name": "gone", "enabled": True, "session_path": str(tmp_path / "gone.session")},
        {"name": "off", "enabled": False},
    ])
    monkeypatch.setattr(real, "config_path", lambda *args, **kwargs: target)
    monkeypatch.setattr(real, "resolve_credentials", lambda row=None: {"source": "account"})
    monkeypatch.setattr(caps, "_vault_session_present", lambda: False)

    payload = caps.probe()
    states = {row["id"]: row["state"] for row in payload["accounts"]}
    assert states == {"ready": "connected", "gone": "missing", "off": "missing"}
    notes = " ".join(payload["notes"])
    assert "gone — the configured session file is not on disk" in notes
    assert "off — disabled in the registry" in notes


def test_an_empty_registry_reports_the_vault_session_it_would_use(tmp_path, monkeypatch):
    """No registry row is not "cannot post": outreach drives the vault session by default."""
    import navig_distribution.telegram_outreach as real

    target = tmp_path / "telegram.json"
    monkeypatch.setattr(real, "config_path", lambda *args, **kwargs: target)
    monkeypatch.setattr(caps, "_vault_session_present", lambda: True)

    payload = caps.probe()
    (row,) = payload["accounts"]
    assert row["id"] == "vault"
    assert row["state"] == "connected"
    assert "notes" not in payload
