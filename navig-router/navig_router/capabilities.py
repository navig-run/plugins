"""What each model can actually do — and what a request therefore requires.

A capability matrix sits between the alias chain and the provider call: an
image request may only route to a model that accepts images, a ``tools`` request
only to one that can call functions, and a prompt larger than a model's window
never reaches that model at all.

Three layers, each overriding the last:

1. :data:`BUILTIN_CAPABILITIES` — the known providers and models shipped with
   the router;
2. a provider's ``capabilities:`` block (per model, or ``"*"`` for all of it);
3. per-request requirements derived from the body, which *filter* candidates.

If no candidate satisfies a requirement the router answers ``400`` with the
requirement and every model's matrix — it never silently sends an image to a
text-only model.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .pricing import estimate_prompt_tokens

#: The five fields a model advertises, and a request can require.
CAPABILITY_FIELDS = ("context_window", "tools", "vision", "json_mode", "streaming")
BOOLEAN_FIELDS = ("tools", "vision", "json_mode", "streaming")

#: Unknown models get a conservative window and no vision claim.
DEFAULT_CONTEXT_WINDOW = 128_000

#: Model-name patterns → capability matrix, most specific first.
BUILTIN_CAPABILITIES: tuple[tuple[str, dict[str, Any]], ...] = (
    ("claude-opus", {"context_window": 200_000, "vision": True}),
    ("claude-sonnet", {"context_window": 200_000, "vision": True}),
    ("claude-haiku", {"context_window": 200_000, "vision": True}),
    ("gpt-5", {"context_window": 400_000, "vision": True}),
    ("gpt-4.1-nano", {"context_window": 1_047_576, "vision": True}),
    ("gpt-4.1-mini", {"context_window": 1_047_576, "vision": True}),
    ("gpt-4.1", {"context_window": 1_047_576, "vision": True}),
    ("o4-mini", {"context_window": 200_000, "vision": True}),
    ("o3", {"context_window": 200_000, "vision": True}),
    ("deepseek-reasoner", {"context_window": 128_000, "vision": False}),
    ("deepseek-chat", {"context_window": 128_000, "vision": False}),
    ("gemini-2.5-pro", {"context_window": 1_048_576, "vision": True}),
    ("gemini-2.5-flash", {"context_window": 1_048_576, "vision": True}),
    ("gemini", {"context_window": 1_000_000, "vision": True}),
    ("mimo-v2.6", {"context_window": 1_000_000, "vision": False}),
    ("llama3.2", {"context_window": 131_072, "vision": False}),
    ("qwen2.5", {"context_window": 131_072, "vision": False}),
)

#: A model id's shape that means "this is a chat model": tools, JSON, streaming.
_GENERIC = {"tools": True, "json_mode": True, "streaming": True, "vision": False}


@dataclass(frozen=True)
class Capabilities:
    """One model's matrix. ``source`` records where the values came from."""

    context_window: int = DEFAULT_CONTEXT_WINDOW
    tools: bool = True
    vision: bool = False
    json_mode: bool = True
    streaming: bool = True
    source: str = "default"

    def public(self) -> dict[str, Any]:
        """The shape ``/v1/models`` exposes (no internal provenance)."""
        return {
            "context_window": self.context_window,
            "tools": self.tools,
            "vision": self.vision,
            "json_mode": self.json_mode,
            "streaming": self.streaming,
        }

    def lacks(self, requirement: Requirement) -> list[str]:
        """The requirements this model does not meet, as short reasons."""
        reasons: list[str] = []
        for field in BOOLEAN_FIELDS:
            if getattr(requirement, field) and not getattr(self, field):
                reasons.append(field)
        if requirement.context_tokens > self.context_window:
            reasons.append(
                f"context_window ({requirement.context_tokens} > {self.context_window})")
        return reasons


def builtin_capabilities(model: str) -> tuple[Capabilities, str]:
    """The shipped matrix for a model id (provider prefix is ignored)."""
    name = str(model or "").strip().lower()
    bare = name.split("/", 1)[1] if "/" in name else name
    for pattern, values in BUILTIN_CAPABILITIES:
        if pattern in bare:
            merged = {**_GENERIC, **values}
            return _make(merged, source="built-in"), "built-in"
    return _make(_GENERIC, source="default"), "default"


def _make(values: dict[str, Any], *, source: str) -> Capabilities:
    return Capabilities(
        context_window=max(1, int(values.get("context_window", DEFAULT_CONTEXT_WINDOW))),
        tools=bool(values.get("tools", True)),
        vision=bool(values.get("vision", False)),
        json_mode=bool(values.get("json_mode", True)),
        streaming=bool(values.get("streaming", True)),
        source=source,
    )


def merge_capabilities(base: Capabilities, raw: dict[str, Any] | None,
                       *, source: str = "config") -> Capabilities:
    """Apply a provider's ``capabilities:`` entry over a base matrix."""
    if not raw:
        return base
    values = {
        "context_window": base.context_window,
        "tools": base.tools,
        "vision": base.vision,
        "json_mode": base.json_mode,
        "streaming": base.streaming,
    }
    for field in CAPABILITY_FIELDS:
        if field in raw and raw[field] is not None:
            values[field] = raw[field]
    return _make(values, source=source)


@dataclass(frozen=True)
class Requirement:
    """What one request needs from a model, derived from its body."""

    vision: bool = False
    tools: bool = False
    json_mode: bool = False
    streaming: bool = False
    context_tokens: int = 0

    def active(self) -> bool:
        return any((self.vision, self.tools, self.json_mode, self.streaming,
                    self.context_tokens))

    def public(self) -> dict[str, Any]:
        return {
            "vision": self.vision,
            "tools": self.tools,
            "json_mode": self.json_mode,
            "streaming": self.streaming,
            "context_tokens": self.context_tokens,
        }

    def describe(self) -> str:
        """A compact phrase for error messages and the CLI."""
        parts = [
            field for field in BOOLEAN_FIELDS if getattr(self, field)
        ]
        if self.context_tokens:
            parts.append(f"{self.context_tokens:,} context tokens")
        return ", ".join(parts) or "nothing beyond a chat completion"


def requirements_for(body: dict[str, Any], *,
                     prompt_tokens: int | None = None) -> Requirement:
    """Derive the capability requirement from a canonical request body."""
    messages = body.get("messages") if isinstance(body, dict) else None
    context_tokens = (
        int(prompt_tokens) if prompt_tokens is not None else estimate_prompt_tokens(body or {})
    )
    explicit_output = body.get("max_tokens") or body.get("max_completion_tokens") or 0
    try:
        context_tokens += max(0, int(explicit_output))
    except (TypeError, ValueError):
        pass

    return Requirement(
        vision=_has_image(messages),
        tools=_has_tools(body),
        json_mode=_wants_json(body),
        streaming=bool(body.get("stream")),
        context_tokens=context_tokens,
    )


def _iter_parts(content: Any):
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                yield part
            elif isinstance(part, str):
                continue
    elif isinstance(content, dict):
        yield content


def _has_image(messages: Any) -> bool:
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict):
            continue
        for part in _iter_parts(message.get("content")):
            kind = str(part.get("type") or "").lower()
            if kind in ("image_url", "image", "input_image"):
                return True
            if part.get("image_url") or part.get("image"):
                return True
    return False


def _has_tools(body: dict[str, Any]) -> bool:
    tools = body.get("tools")
    if isinstance(tools, (list, tuple)) and tools:
        return True
    if isinstance(tools, dict) and tools:
        return True
    choice = body.get("tool_choice")
    return bool(choice) and str(choice).lower() not in ("none", "auto")


def _wants_json(body: dict[str, Any]) -> bool:
    value = body.get("response_format")
    if isinstance(value, str):
        return value.strip().lower() in ("json", "json_object", "json_schema")
    if isinstance(value, dict):
        kind = str(value.get("type") or "").strip().lower()
        return kind in ("json", "json_object", "json_schema")
    return False


class CapabilityIndex:
    """Resolve a target's matrix from built-ins + the provider's overrides.

    Built once from the registry; :meth:`for_target` is a pure read afterwards,
    so routing decisions stay thread-safe.
    """

    def __init__(self, providers: dict[str, Any]) -> None:
        self._cache: dict[tuple[str, str], Capabilities] = {}
        for provider in providers.values():
            for local, upstream in provider.models.items():
                caps = self._resolve(provider, local, upstream)
                self._cache[(provider.id, upstream)] = caps
                self._cache[(provider.id, local)] = caps

    def for_target(self, target: Any) -> Capabilities:
        key = (target.provider.id, target.model)
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        local = target.ref.partition("/")[2] or target.model
        return self._resolve(target.provider, local, target.model)

    def for_provider(self, provider: Any, model: str) -> Capabilities:
        """Capabilities for a provider + model id, with or without a Target."""
        hit = self._cache.get((provider.id, model))
        if hit is not None:
            return hit
        return self._resolve(provider, model, model)

    def public_for(self, target: Any) -> dict[str, Any]:
        return self.for_target(target).public()

    def _resolve(self, provider: Any, local: str, upstream: str) -> Capabilities:
        base, _source = builtin_capabilities(upstream)
        raw = getattr(provider, "capabilities", None) or {}
        merged = merge_capabilities(base, raw.get("*"), source="config")
        local_spec = raw.get(local)
        if local_spec:
            merged = merge_capabilities(merged, local_spec, source="config")
        if upstream != local and raw.get(upstream):
            merged = merge_capabilities(merged, raw[upstream], source="config")
        return merged


def union_capabilities(rows: list[Capabilities]) -> dict[str, Any]:
    """What a chain can serve in total: any boolean, the widest window."""
    if not rows:
        return Capabilities().public()
    return {
        "context_window": max(row.context_window for row in rows),
        "tools": any(row.tools for row in rows),
        "vision": any(row.vision for row in rows),
        "json_mode": any(row.json_mode for row in rows),
        "streaming": any(row.streaming for row in rows),
    }
