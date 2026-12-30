"""Reply is the standalone copy of the core Answer: wire parity + same facts.

``Reply.as_dict()`` must match ``core/navig/ui/answer.schema.json`` — the one wire
contract between the core router and every surface. The schema is authored by the
core package (nav-core); this suite validates against the real file (resolved from
the repo, no core import) and skips only if the file is genuinely absent.

Also here: the same-facts fixture the mission asks for — the device name and the
new state must appear in ``speech`` **and** ``display_text`` **and** the table,
rendered from one Answer. No core import at runtime, no LLM, no subprocess.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig_voice.router import CommandResult, RouterClient
from navig_voice.skills.base import ANSWER_SCHEMA_VERSION, STANDALONE_ONLY_KEYS, Reply

#: ``plugins/navig-voice/tests/test_answer_parity.py`` → repo root.
SCHEMA_PATH = Path(__file__).resolve().parents[3] / "core" / "navig" / "ui" / "answer.schema.json"


# ── a tiny structural JSON-Schema validator (no third-party dependency) ─────

_TYPES = {
    "string": str,
    "object": dict,
    "array": list,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
    "null": type(None),
}


def _is(value: object, kind: str) -> bool:
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    expected = _TYPES.get(kind)
    if expected is None:
        return True  # unknown type name: not our contract to enforce
    if kind == "boolean":
        return isinstance(value, bool)
    return isinstance(value, expected)


def _resolved(schema: object, root: dict) -> object:
    if not isinstance(schema, dict):
        return schema
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        node: object = root
        for part in ref[2:].split("/"):
            if not isinstance(node, dict) or part not in node:
                return {}
            node = node[part]
        return node
    return schema


def validate(instance: object, schema: object, root: dict, path: str = "$") -> list[str]:
    """Validate the JSON-Schema subset the Answer contract uses; returns problems."""
    schema = _resolved(schema, root)
    if not isinstance(schema, dict):
        return []
    problems: list[str] = []
    if "anyOf" in schema:
        branches = schema["anyOf"]
        if not any(not validate(instance, branch, root, path) for branch in branches):
            problems.append(f"{path}: matches none of anyOf")
        return problems
    if "oneOf" in schema:
        matched = sum(1 for branch in schema["oneOf"] if not validate(instance, branch, root, path))
        if matched != 1:
            problems.append(f"{path}: matched {matched} of oneOf")
        return problems
    expected = schema.get("type")
    if expected:
        kinds = expected if isinstance(expected, list) else [expected]
        if not any(_is(instance, kind) for kind in kinds):
            problems.append(f"{path}: {type(instance).__name__} is not {expected}")
            return problems
    if "const" in schema and instance != schema["const"]:
        problems.append(f"{path}: expected const {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        problems.append(f"{path}: not one of {schema['enum']!r}")
    if isinstance(instance, dict):
        properties = schema.get("properties") or {}
        for key in schema.get("required", []):
            if key not in instance:
                problems.append(f"{path}.{key}: required")
        extra = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in properties:
                problems.extend(validate(value, properties[key], root, f"{path}.{key}"))
            elif extra is False:
                problems.append(f"{path}.{key}: unexpected key")
    elif isinstance(instance, list) and "items" in schema:
        for index, item in enumerate(instance):
            problems.extend(validate(item, schema["items"], root, f"{path}[{index}]"))
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            problems.append(f"{path}: below minimum")
        if "maximum" in schema and instance > schema["maximum"]:
            problems.append(f"{path}: above maximum")
    return problems


def _schema() -> dict:
    if not SCHEMA_PATH.is_file():
        pytest.skip(f"core Answer schema not written yet: {SCHEMA_PATH}")
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


# ── parity ─────────────────────────────────────────────────────────────────


def _full_reply() -> Reply:
    return Reply(
        speech="Turned on the desk lamp.",
        display_text="desk-lamp: on",
        ok=True,
        intent="home.power",
        skill="router",
        language="en",
        data={"device": "desk-lamp", "state": "on"},
        directives=[{"type": "highlight", "params": {"target": "desk-lamp"}}],
        suggestions=("turn it off",),
        table={"columns": ["device", "state"], "rows": [["desk-lamp", "on"]]},
        json={"device": "desk-lamp", "state": "on"},
        plan={"tool": "home.on", "token": "plan-r1", "destructive": False},
    )


def test_reply_as_dict_matches_the_core_answer_schema():
    schema = _schema()
    payload = _full_reply().as_dict()
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    problems = []
    if properties:
        shared = {key: value for key, value in payload.items() if key in properties}
        problems.extend(validate(shared, schema, schema))
        extras = set(payload) - set(properties)
        problems.extend(
            sorted(
                f"$.{key}: standalone-only field not declared by the core schema"
                for key in extras
                if key not in STANDALONE_ONLY_KEYS
            )
        )
    else:  # a schema without properties still validates the whole envelope
        problems.extend(validate(payload, schema, schema))
    assert problems == []


def test_the_schema_version_is_pinned_on_the_wire():
    schema = _schema()
    payload = _full_reply().as_dict()
    assert payload["schema_version"] == ANSWER_SCHEMA_VERSION == "1"
    # The schema pins the same value as a const; validating the stamp alone proves it.
    assert validate(payload["schema_version"],
                    schema["properties"]["schema_version"], schema) == []


def test_legacy_directive_shapes_normalise_to_the_canonical_wire():
    """Old flat `target` and older `kind` inputs are folded into `{type, params}`."""
    reply = Reply(
        speech="hi",
        directives=[
            {"type": "highlight", "target": "desk-lamp"},
            {"kind": "open"},
        ],
    )

    payload = reply.as_dict()

    assert payload["directives"] == [
        {"type": "highlight", "params": {"target": "desk-lamp"}},
        {"type": "open"},
    ]
    schema = _schema()
    assert validate(payload["directives"], schema["properties"]["directives"], schema) == []


def test_the_standalone_reply_always_carries_the_answer_wire_fields():
    """Runs even before the core schema lands: the field set is the contract."""
    payload = Reply(speech="hello").as_dict()
    assert {
        "ok",
        "speech",
        "display_text",
        "intent",
        "skill",
        "language",
        "data",
        "directives",
        "suggestions",
        "table",
        "json",
        "schema_version",
    } <= set(payload)


def test_reply_round_trips_through_the_wire():
    original = _full_reply()
    restored = Reply.from_dict(original.as_dict())
    assert restored == original


# ── the same facts, in every channel ───────────────────────────────────────


class _FakeRouterCli:
    """Scripted `navig ask`: one mutating plan, one committed Answer."""

    def __init__(self, committed: dict) -> None:
        self.committed = committed
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout: float) -> CommandResult:
        self.calls.append(list(argv))
        args = list(argv[2:])
        if args[:1] == ["--help"]:
            return CommandResult(ok=True, stdout="--plan --execute --commit --json")
        if "--commit" in args:
            return CommandResult(ok=True, stdout=json.dumps(self.committed))
        return CommandResult(
            ok=True,
            stdout=json.dumps(
                {
                    "ok": True,
                    "speech": "I would turn on the desk lamp.",
                    "display_text": "desk-lamp: on",
                    "plan": {"tool": "home.on", "token": "plan-r1", "destructive": False},
                }
            ),
        )


def test_the_device_name_and_new_state_agree_in_speech_display_and_table(make_engine):
    committed = {
        "ok": True,
        "speech": "Turned on the desk lamp.",
        "display_text": "desk-lamp: on",
        "table": {"columns": ["device", "state"], "rows": [["desk-lamp", "on"]]},
        "json": {"device": "desk-lamp", "state": "on"},
        "data": {"device": "desk-lamp"},
    }
    engine = make_engine(router=RouterClient(runner=_FakeRouterCli(committed)))

    reply = engine.ask("turn on the desk lamp")

    spoken = reply.speech.lower()
    written = reply.display_text.lower()
    assert "desk lamp" in spoken and "on" in spoken
    assert "desk-lamp" in written and "on" in written
    assert reply.table is not None
    assert reply.table["rows"] == [["desk-lamp", "on"]]
    # The machine payload is the same answer, not a fourth rendering.
    assert reply.json == committed["json"]
