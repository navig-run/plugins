"""A small JSON-Schema validator for the subset the plugin's schemas use.

NAVIG deliberately has no ``jsonschema`` dependency (audited 2026-10-20: hand-rolled
validators are the house pattern), so the contract tests validate against the shipped schemas
with this ~80-line subset: type, required, properties, additionalProperties, items, enum,
const, pattern, minimum/maximum, oneOf and local ``$ref`` files.

If a schema grows a keyword this validator does not understand, the test FAILS (`KeyError` /
assertion) instead of silently ignoring the rule — an unenforced contract is worse than none.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

SUPPORTED = {
    "type", "required", "properties", "additionalProperties", "items", "enum", "const",
    "pattern", "minimum", "maximum", "minLength", "maxLength", "oneOf", "description",
    "title", "$schema", "$id",
    "$ref", "$comment", "$defs",
}

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "null": type(None),
}


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def validate(instance: Any, schema: dict[str, Any], *, root: Path | None = None, path: str = "$") -> list[str]:
    """Return a list of human-readable violations (empty means valid)."""
    errors: list[str] = []
    unknown = set(schema) - SUPPORTED
    assert not unknown, f"schema keyword(s) not implemented by this validator: {sorted(unknown)}"

    if "$ref" in schema:
        ref = schema["$ref"]
        if ref.startswith("#/"):
            root_schema = schema
            node: Any = root_schema
            for part in ref[2:].split("/"):
                node = node[part]
            return validate(instance, node, root=root, path=path)
        target = (root or Path(".")) / ref
        return validate(instance, load(target), root=target.parent, path=path)

    expected = schema.get("type")
    if expected is not None:
        options = expected if isinstance(expected, list) else [expected]
        ok = False
        for option in options:
            klass = _TYPES[option]
            if option in ("integer", "number") and isinstance(instance, bool):
                continue
            if isinstance(instance, klass):
                ok = True
                break
        if not ok:
            errors.append(f"{path}: expected {options}, got {type(instance).__name__}")
            return errors

    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {instance!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} is not one of {schema['enum']}")
    if "pattern" in schema and isinstance(instance, str):
        if re.search(schema["pattern"], instance) is None:
            errors.append(f"{path}: {instance!r} does not match {schema['pattern']!r}")
    if "minLength" in schema and isinstance(instance, str):
        if len(instance) < schema["minLength"]:
            errors.append(f"{path}: shorter than minLength {schema['minLength']}")
    if "maxLength" in schema and isinstance(instance, str):
        if len(instance) > schema["maxLength"]:
            errors.append(f"{path}: longer than maxLength {schema['maxLength']}")
    if "minimum" in schema and isinstance(instance, (int, float)):
        if instance < schema["minimum"]:
            errors.append(f"{path}: {instance} < minimum {schema['minimum']}")
    if "maximum" in schema and isinstance(instance, (int, float)):
        if instance > schema["maximum"]:
            errors.append(f"{path}: {instance} > maximum {schema['maximum']}")

    if isinstance(instance, dict):
        for key in schema.get("required") or []:
            if key not in instance:
                errors.append(f"{path}: missing required property {key!r}")
        properties = schema.get("properties") or {}
        for key, value in instance.items():
            if key in properties:
                errors.extend(
                    validate(value, properties[key], root=root, path=f"{path}.{key}")
                )
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected property {key!r}")
    if isinstance(instance, list) and "items" in schema:
        for index, value in enumerate(instance):
            errors.extend(validate(value, schema["items"], root=root, path=f"{path}[{index}]"))

    if "oneOf" in schema:
        matches = []
        for option in schema["oneOf"]:
            if not validate(instance, option, root=root, path=path):
                matches.append(option)
        if len(matches) != 1:
            errors.append(f"{path}: {len(matches)} oneOf branches matched (expected exactly 1)")
    return errors


def schema_root() -> Path:
    return Path(__file__).resolve().parents[1] / "navig_youtube_music" / "schemas"
