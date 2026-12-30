"""`navig matrix bridge deploy` — the stack it starts, and where it looks for it.

Two defects lived here unnoticed because the plugin had no tests at all:

* the deploy directory resolved to ``plugins/navig-matrix/deploy/synapse``, which has never
  existed since the command moved out of core, so ``bridge deploy`` failed on every machine;
* every image was ``:latest``, against the pinned-image rule.
"""

from __future__ import annotations

import re
from pathlib import Path

import navig_matrix.commands.matrix as matrix

_REPO = Path(__file__).resolve().parents[3]
_COMPOSE = _REPO / "core" / "deploy" / "synapse" / "docker-compose.yml"
_IMAGE = re.compile(r"^\s*image:\s*(\S+)\s*$", re.M)


def _compose_images() -> list[str]:
    return _IMAGE.findall(_COMPOSE.read_text(encoding="utf-8"))


def test_the_compose_file_is_where_this_test_expects_it():
    """Everything below would pass vacuously over a moved file."""
    assert _COMPOSE.is_file(), "core/deploy/synapse/docker-compose.yml moved — update this test"
    assert len(_compose_images()) >= 5  # postgres, synapse, three bridges


def test_no_image_in_the_stack_floats():
    floating = [
        image
        for image in [*_compose_images(), *(m["image"] for m in matrix._BRIDGE_META.values())]
        if ":" not in image.rsplit("/", 1)[-1] or image.endswith(":latest")
    ]
    assert floating == []


def test_the_plugin_pulls_the_images_the_compose_file_starts():
    """`bridge deploy` pulls from `_BRIDGE_META`, then `compose up` uses the file: one tag."""
    compose = set(_compose_images())
    for key, meta in matrix._BRIDGE_META.items():
        assert meta["image"] in compose, f"{key}: {meta['image']} is not in the compose file"


def test_a_checkout_resolves_to_the_real_stack(monkeypatch, tmp_path):
    monkeypatch.setattr(matrix, "_INSTALLED_DEPLOY_DIR", str(tmp_path / "not-installed"))
    assert matrix._bridge_deploy_dir() == _COMPOSE.parent


def test_the_installed_stack_wins_over_a_checkout(monkeypatch, tmp_path):
    installed = tmp_path / "synapse"
    installed.mkdir()
    (installed / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr(matrix, "_INSTALLED_DEPLOY_DIR", str(installed))
    assert matrix._bridge_deploy_dir() == installed


def test_a_missing_stack_is_reported_with_the_places_looked(monkeypatch, tmp_path):
    monkeypatch.setattr(
        matrix, "_bridge_deploy_candidates", lambda: [tmp_path / "a", tmp_path / "b"]
    )
    ok, message = matrix.deploy_bridge_stack()
    assert ok is False
    assert str(tmp_path / "a") in message and str(tmp_path / "b") in message
