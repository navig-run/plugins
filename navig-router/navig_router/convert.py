"""Wire-shape conversion — OpenAI chat completions ↔ Anthropic messages.

The router's canonical shape is OpenAI's chat-completions JSON. This module owns
the two directions a native router needs:

* an OpenAI client talking to an Anthropic provider (``POST /v1/chat/completions``
  with a Claude target), and
* an Anthropic client (Claude Code) talking to any provider
  (``POST /v1/messages`` with a DeepSeek target).

Tool calls, images, stop reasons, usage and streaming events are translated in
both directions. Pure functions only — no I/O, no configuration, easy to test.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from .pricing import estimate_tokens
from .transport import ProviderHTTPError

# ── stop reasons ────────────────────────────────────────────────────────────

_TO_OPENAI_STOP = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
    "pause_turn": "stop",
}

_TO_ANTHROPIC_STOP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refusal",
}


# ── requests: OpenAI → Anthropic ────────────────────────────────────────────


def openai_to_anthropic_request(body: dict[str, Any], upstream_model: str, *,
                                max_tokens_default: int = 4096) -> dict[str, Any]:
    """Translate an OpenAI chat-completions body into an Anthropic messages body."""
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []

    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        if role in ("system", "developer"):
            text = _text_of(message.get("content"))
            if text:
                system_parts.append(text)
            continue
        if role == "assistant":
            blocks = _assistant_to_anthropic(message)
            if blocks:
                _append(messages, "assistant", blocks)
            continue
        if role == "tool":
            content = _tool_result_text(message.get("content"))
            _append(messages, "user", [{
                "type": "tool_result",
                "tool_use_id": str(message.get("tool_call_id") or ""),
                "content": content,
            }])
            continue
        blocks = _content_to_anthropic(message.get("content"))
        if blocks:
            _append(messages, "user", blocks)

    system = body.get("system")
    if isinstance(system, str) and system.strip():
        system_parts.insert(0, system)
    elif isinstance(system, list):
        joined = _text_of(system)
        if joined:
            system_parts.insert(0, joined)

    payload: dict[str, Any] = {
        "model": upstream_model,
        "max_tokens": int(
            body.get("max_tokens")
            or body.get("max_completion_tokens")
            or max_tokens_default
        ),
        "messages": _merge_adjacent(messages),
    }
    if system_parts:
        payload["system"] = "\n\n".join(part for part in system_parts if part.strip())
    for key in ("temperature", "top_p"):
        if body.get(key) is not None:
            payload[key] = body[key]
    stop = body.get("stop") or body.get("stop_sequences")
    if stop:
        payload["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    tools = _tools_to_anthropic(body.get("tools"))
    if tools:
        payload["tools"] = tools
        choice = _tool_choice_to_anthropic(body.get("tool_choice"))
        if choice:
            payload["tool_choice"] = choice
    if body.get("stream"):
        payload["stream"] = True
    return payload


def _assistant_to_anthropic(message: dict[str, Any]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    text = _text_of(message.get("content"))
    if text:
        blocks.append({"type": "text", "text": text})
    for index, call in enumerate(message.get("tool_calls") or []):
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        blocks.append({
            "type": "tool_use",
            "id": str(call.get("id") or f"toolu_{index}"),
            "name": str(function.get("name") or "tool"),
            "input": _arguments_to_object(function.get("arguments")),
        })
    return blocks


def _content_to_anthropic(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        return []
    blocks: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            if part:
                blocks.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in ("text", "input_text"):
            text = str(part.get("text") or "")
            if text:
                blocks.append({"type": "text", "text": text})
        elif kind == "image_url":
            image = _image_to_anthropic(part)
            if image:
                blocks.append(image)
    return blocks


def _image_to_anthropic(part: dict[str, Any]) -> dict[str, Any] | None:
    value = part.get("image_url")
    url = value.get("url") if isinstance(value, dict) else value
    url = str(url or "")
    if not url:
        return None
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        media = header[5:].split(";")[0] or "image/png"
        return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def _tools_to_anthropic(tools: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if tool.get("type") == "function" else tool
        if not isinstance(function, dict):
            continue
        name = str(function.get("name") or "").strip()
        if not name:
            continue
        out.append({
            "name": name,
            "description": str(function.get("description") or ""),
            "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
        })
    return out


def _tool_choice_to_anthropic(choice: Any) -> dict[str, Any] | None:
    if choice is None:
        return None
    if isinstance(choice, str):
        return {"auto": {"type": "auto"}, "required": {"type": "any"},
                "none": {"type": "none"}}.get(choice)
    if isinstance(choice, dict):
        kind = str(choice.get("type") or "")
        if kind == "function":
            name = (choice.get("function") or {}).get("name")
            if name:
                return {"type": "tool", "name": str(name)}
    return None


# ── requests: Anthropic → OpenAI ────────────────────────────────────────────


def anthropic_to_openai_request(body: dict[str, Any]) -> dict[str, Any]:
    """Translate an Anthropic messages body into an OpenAI chat-completions body."""
    messages: list[dict[str, Any]] = []
    system = _text_of(body.get("system"))
    if system:
        messages.append({"role": "system", "content": system})

    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        content = message.get("content")
        if role == "assistant":
            text_parts: list[str] = []
            calls: list[dict[str, Any]] = []
            for block in _blocks(content):
                kind = block.get("type")
                if kind == "text":
                    text_parts.append(str(block.get("text") or ""))
                elif kind == "tool_use":
                    calls.append({
                        "id": str(block.get("id") or ""),
                        "type": "function",
                        "function": {
                            "name": str(block.get("name") or ""),
                            "arguments": json.dumps(block.get("input") or {}),
                        },
                    })
            if text_parts or calls:
                messages.append({
                    "role": "assistant",
                    "content": "".join(text_parts) or None,
                    **({"tool_calls": calls} if calls else {}),
                })
            continue

        tool_messages: list[dict[str, Any]] = []
        parts: list[dict[str, Any]] = []
        for block in _blocks(content):
            kind = block.get("type")
            if kind == "tool_result":
                text = _tool_result_text(block.get("content"))
                if block.get("is_error"):
                    text = f"Error: {text}"
                tool_messages.append({
                    "role": "tool",
                    "tool_call_id": str(block.get("tool_use_id") or ""),
                    "content": text,
                })
            elif kind == "text":
                text = str(block.get("text") or "")
                if text:
                    parts.append({"type": "text", "text": text})
            elif kind == "image":
                image = _image_to_openai(block)
                if image:
                    parts.append(image)
        messages.extend(tool_messages)
        if parts:
            if all(part.get("type") == "text" for part in parts):
                messages.append({"role": "user",
                                 "content": "".join(part["text"] for part in parts)})
            else:
                messages.append({"role": "user", "content": parts})

    payload: dict[str, Any] = {"model": body.get("model") or "", "messages": messages}
    if body.get("max_tokens") is not None:
        payload["max_tokens"] = int(body["max_tokens"])
    for key in ("temperature", "top_p", "stream"):
        if body.get(key) is not None:
            payload[key] = body[key]
    stop = body.get("stop_sequences")
    if stop:
        payload["stop"] = stop
    tools = _tools_to_openai(body.get("tools"))
    if tools:
        payload["tools"] = tools
        choice = _tool_choice_to_openai(body.get("tool_choice"))
        if choice is not None:
            payload["tool_choice"] = choice
    return payload


def _image_to_openai(block: dict[str, Any]) -> dict[str, Any] | None:
    source = block.get("source") or {}
    kind = source.get("type")
    if kind == "base64":
        media = source.get("media_type") or "image/png"
        return {"type": "image_url",
                "image_url": {"url": f"data:{media};base64,{source.get('data') or ''}"}}
    if kind == "url" and source.get("url"):
        return {"type": "image_url", "image_url": {"url": str(source["url"])}}
    return None


def _tools_to_openai(tools: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": str(tool.get("description") or ""),
                "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
            },
        })
    return out


def _tool_choice_to_openai(choice: Any) -> Any:
    if choice is None:
        return None
    if isinstance(choice, dict):
        kind = choice.get("type")
        if kind == "auto":
            return "auto"
        if kind == "any":
            return "required"
        if kind == "none":
            return "none"
        if kind == "tool" and choice.get("name"):
            return {"type": "function", "function": {"name": str(choice["name"])}}
    if isinstance(choice, str):
        return choice
    return None


# ── responses: Anthropic → canonical OpenAI ─────────────────────────────────


def anthropic_to_openai_response(response: dict[str, Any], requested_model: str) -> dict[str, Any]:
    text_parts: list[str] = []
    calls: list[dict[str, Any]] = []
    for index, block in enumerate(response.get("content") or []):
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text_parts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            calls.append({
                "id": str(block.get("id") or f"call_{index}"),
                "type": "function",
                "function": {
                    "name": str(block.get("name") or ""),
                    "arguments": json.dumps(block.get("input") or {}),
                },
            })
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
    if calls:
        message["tool_calls"] = calls
    usage = response.get("usage") or {}
    return {
        "id": _chat_id(response.get("id")),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested_model,
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": _TO_OPENAI_STOP.get(str(response.get("stop_reason") or ""), "stop"),
        }],
        "usage": {
            "prompt_tokens": int(usage.get("input_tokens") or 0),
            "completion_tokens": int(usage.get("output_tokens") or 0),
            "total_tokens": int(usage.get("input_tokens") or 0)
            + int(usage.get("output_tokens") or 0),
        },
    }


# ── responses: canonical OpenAI → Anthropic ─────────────────────────────────


def openai_to_anthropic_response(response: dict[str, Any], requested_model: str) -> dict[str, Any]:
    choice = (response.get("choices") or [{}])[0] if response.get("choices") else {}
    message = choice.get("message") or {}
    blocks: list[dict[str, Any]] = []
    text = message.get("content")
    if isinstance(text, list):
        text = "".join(str(part.get("text") or "") for part in text if isinstance(part, dict))
    if text:
        blocks.append({"type": "text", "text": str(text)})
    for index, call in enumerate(message.get("tool_calls") or []):
        function = call.get("function") or {}
        blocks.append({
            "type": "tool_use",
            "id": str(call.get("id") or f"toolu_{index}"),
            "name": str(function.get("name") or ""),
            "input": _arguments_to_object(function.get("arguments")),
        })
    usage = response.get("usage") or {}
    details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
    prompt = int(usage.get("prompt_tokens") or 0) if isinstance(usage, dict) else 0
    completion = int(usage.get("completion_tokens") or 0) if isinstance(usage, dict) else 0
    out_usage: dict[str, Any] = {"input_tokens": prompt, "output_tokens": completion}
    if isinstance(details, dict) and details.get("cached_tokens"):
        out_usage["cache_read_input_tokens"] = int(details["cached_tokens"])
    return {
        "id": _message_id(response.get("id")),
        "type": "message",
        "role": "assistant",
        "model": requested_model,
        "content": blocks,
        "stop_reason": _TO_ANTHROPIC_STOP.get(
            str(choice.get("finish_reason") or "stop"), "end_turn"),
        "stop_sequence": None,
        "usage": out_usage,
    }


def normalise_openai_response(response: dict[str, Any], requested_model: str) -> dict[str, Any]:
    """Keep an OpenAI response canonical while binding it to the requested name."""
    out = dict(response)
    out["model"] = requested_model
    if not out.get("object"):
        out["object"] = "chat.completion"
    if "created" not in out:
        out["created"] = int(time.time())
    return out


# ── streaming: provider events → canonical chunks ───────────────────────────


async def openai_events(
    events: AsyncIterator[tuple[str | None, str]],
) -> AsyncIterator[dict[str, Any]]:
    """Yield canonical chunks from an OpenAI-style SSE stream."""
    async for _event, data in events:
        payload = _payload(data)
        if payload is None or payload == "[DONE]":
            if payload == "[DONE]":
                return
            continue
        if isinstance(payload, dict) and "error" in payload:
            raise _stream_error(payload)
        if isinstance(payload, dict):
            yield payload


async def anthropic_events(events: AsyncIterator[tuple[str | None, str]],
                           requested_model: str) -> AsyncIterator[dict[str, Any]]:
    """Yield canonical chunks from an Anthropic-style SSE stream."""
    created = int(time.time())
    message_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    tool_indexes: dict[int, int] = {}
    input_tokens = 0
    output_tokens = 0
    finished = False
    sent_role = False

    async for event, data in events:
        payload = _payload(data)
        if payload is None or payload == "[DONE]":
            continue
        if not isinstance(payload, dict):
            continue
        kind = str(payload.get("type") or event or "")
        if kind == "error":
            raise _stream_error(payload)
        if kind == "ping":
            continue
        if kind != "message_start" and not sent_role:
            sent_role = True
            yield _chunk(message_id, requested_model, created, {"role": "assistant"})
        if kind == "message_start":
            message = payload.get("message") or {}
            message_id = _chat_id(message.get("id"))
            usage = message.get("usage") or {}
            input_tokens = int(usage.get("input_tokens") or 0)
            output_tokens = int(usage.get("output_tokens") or 0)
            sent_role = True
            yield _chunk(message_id, requested_model, created, {"role": "assistant"},
                         usage={"prompt_tokens": input_tokens, "completion_tokens": 0})
            continue
        if kind == "content_block_start":
            block = payload.get("content_block") or {}
            if block.get("type") == "tool_use":
                index = int(payload.get("index") or 0)
                tool_index = len(tool_indexes)
                tool_indexes[index] = tool_index
                yield _chunk(message_id, requested_model, created, {
                    "tool_calls": [{
                        "index": tool_index,
                        "id": str(block.get("id") or ""),
                        "type": "function",
                        "function": {"name": str(block.get("name") or ""), "arguments": ""},
                    }]
                })
            continue
        if kind == "content_block_delta":
            delta = payload.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                yield _chunk(message_id, requested_model, created, {"content": delta["text"]})
            elif delta.get("type") == "input_json_delta" and delta.get("partial_json"):
                block_index = int(payload.get("index") or 0)
                tool_index = tool_indexes.get(block_index, 0)
                yield _chunk(message_id, requested_model, created, {
                    "tool_calls": [{
                        "index": tool_index,
                        "function": {"arguments": str(delta["partial_json"])},
                    }]
                })
            continue
        if kind == "message_delta":
            delta = payload.get("delta") or {}
            usage = payload.get("usage") or {}
            output_tokens = int(usage.get("output_tokens") or output_tokens)
            finish = _TO_OPENAI_STOP.get(str(delta.get("stop_reason") or ""), "stop")
            finished = True
            yield _chunk(
                message_id, requested_model, created, {},
                finish_reason=finish,
                usage={"prompt_tokens": input_tokens, "completion_tokens": output_tokens},
            )
            continue
        if kind == "message_stop":
            break

    if not finished:
        yield _chunk(message_id, requested_model, created, {}, finish_reason="stop",
                     usage={"prompt_tokens": input_tokens, "completion_tokens": output_tokens})


# ── streaming: canonical chunks → Anthropic events ──────────────────────────


async def canonical_to_anthropic_events(
    chunks: AsyncIterator[dict[str, Any]],
    requested_model: str,
    *,
    input_tokens: int = 0,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Turn canonical OpenAI chunks into Anthropic SSE ``(event, payload)`` pairs."""
    state = _AnthropicStream(requested_model, input_tokens=input_tokens)
    async for chunk in chunks:
        for event in state.feed(chunk):
            yield event
    for event in state.finish():
        yield event


class _AnthropicStream:
    def __init__(self, model: str, *, input_tokens: int = 0) -> None:
        self.model = model
        self.message_id = f"msg_{uuid.uuid4().hex[:24]}"
        self.initial_input_tokens = max(0, int(input_tokens))
        self.input_tokens = self.initial_input_tokens
        self.output_tokens = 0
        self.next_block = 0
        self.text_block: int | None = None
        self.tool_blocks: dict[int, int] = {}
        self.open_blocks: set[int] = set()
        self.started = False
        self.finished = False
        self.finish_reason = "stop"
        self.text_chars = 0
        self.tool_chars = 0

    def feed(self, chunk: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        events: list[tuple[str, dict[str, Any]]] = []
        if not self.started:
            events.extend(self._start(chunk))
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            self.input_tokens = int(usage.get("prompt_tokens") or self.input_tokens)
            self.output_tokens = int(usage.get("completion_tokens") or self.output_tokens)
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            text = delta.get("content")
            if text:
                if self.text_block is None:
                    self.text_block = self._open("text")
                    events.append(("content_block_start", {
                        "type": "content_block_start",
                        "index": self.text_block,
                        "content_block": {"type": "text", "text": ""},
                    }))
                self.text_chars += len(str(text))
                events.append(("content_block_delta", {
                    "type": "content_block_delta",
                    "index": self.text_block,
                    "delta": {"type": "text_delta", "text": str(text)},
                }))
            for call in delta.get("tool_calls") or []:
                index = int(call.get("index") or 0)
                function = call.get("function") or {}
                if index not in self.tool_blocks:
                    if self.text_block is not None and self.text_block in self.open_blocks:
                        events.append(("content_block_stop", {
                            "type": "content_block_stop", "index": self.text_block,
                        }))
                        self.open_blocks.discard(self.text_block)
                        self.text_block = None
                    block = self._open("tool")
                    self.tool_blocks[index] = block
                    events.append(("content_block_start", {
                        "type": "content_block_start",
                        "index": block,
                        "content_block": {
                            "type": "tool_use",
                            "id": str(call.get("id") or f"toolu_{uuid.uuid4().hex[:20]}"),
                            "name": str(function.get("name") or "tool"),
                            "input": {},
                        },
                    }))
                arguments = function.get("arguments")
                if arguments:
                    self.tool_chars += len(str(arguments))
                    events.append(("content_block_delta", {
                        "type": "content_block_delta",
                        "index": self.tool_blocks[index],
                        "delta": {"type": "input_json_delta", "partial_json": str(arguments)},
                    }))
            finish = choice.get("finish_reason")
            if finish:
                # Defer the close until the stream actually ends: an OpenAI
                # provider sends a final usage-only chunk AFTER finish_reason, and
                # closing now would report an estimate instead of its numbers.
                self.finish_reason = str(finish)
        return events

    def finish(self) -> list[tuple[str, dict[str, Any]]]:
        events: list[tuple[str, dict[str, Any]]] = []
        if not self.started:
            events.extend(self._start({}))
        events.extend(self._finish())
        return events

    def _start(self, chunk: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        self.started = True
        raw_id = str(chunk.get("id") or "")
        if raw_id:
            self.message_id = raw_id if raw_id.startswith("msg_") else f"msg_{raw_id}"
        usage = chunk.get("usage")
        if isinstance(usage, dict) and usage.get("prompt_tokens"):
            self.input_tokens = int(usage["prompt_tokens"])
        return [("message_start", {
            "type": "message_start",
            "message": {
                "id": self.message_id,
                "type": "message",
                "role": "assistant",
                "model": self.model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": self.input_tokens, "output_tokens": 0},
            },
        })]

    def _finish(self) -> list[tuple[str, dict[str, Any]]]:
        if self.finished:
            return []
        self.finished = True
        events: list[tuple[str, dict[str, Any]]] = []
        for block in sorted(self.open_blocks):
            events.append(("content_block_stop", {"type": "content_block_stop", "index": block}))
        self.open_blocks.clear()
        if not self.output_tokens:
            # No provider usage arrived: report a marked estimate, not a silent zero.
            self.output_tokens = max(
                1, (self.text_chars + self.tool_chars + 3) // 4
            ) if (self.text_chars or self.tool_chars) else 0
        events.append(("message_delta", {
            "type": "message_delta",
            "delta": {
                "stop_reason": _TO_ANTHROPIC_STOP.get(self.finish_reason, "end_turn"),
                "stop_sequence": None,
            },
            "usage": {"output_tokens": self.output_tokens},
        }))
        events.append(("message_stop", {"type": "message_stop"}))
        return events

    def _open(self, kind: str) -> int:
        index = self.next_block
        self.next_block += 1
        self.open_blocks.add(index)
        return index


def count_input_tokens(body: dict[str, Any]) -> int:
    """The estimate behind ``POST /v1/messages/count_tokens``."""
    text = json.dumps({key: body.get(key) for key in ("system", "messages", "tools")},
                      ensure_ascii=False, default=str)
    return max(1, estimate_tokens(text))


# ── helpers ─────────────────────────────────────────────────────────────────


def _chunk(message_id: str, model: str, created: int, delta: dict[str, Any], *,
           finish_reason: str | None = None,
           usage: dict[str, int] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": message_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        total = int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
        payload["usage"] = {
            "prompt_tokens": int(usage.get("prompt_tokens", 0)),
            "completion_tokens": int(usage.get("completion_tokens", 0)),
            "total_tokens": total,
        }
    return payload


def _payload(data: str) -> Any:
    try:
        return json.loads(data)
    except (TypeError, ValueError):
        return None


def _stream_error(payload: dict[str, Any]) -> ProviderHTTPError:
    error = payload.get("error") if isinstance(payload.get("error"), dict) else payload
    message = str(error.get("message") or "the provider stream reported an error")
    code = str(error.get("type") or error.get("code") or "stream_error")
    return ProviderHTTPError(502, message, code=code)


def _text_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    parts: list[str] = []
    for item in value:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict) and item.get("type") in ("text", "input_text"):
            parts.append(str(item.get("text") or ""))
    return "\n".join(part for part in parts if part)


def _blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        return [item for item in content if isinstance(item, dict)]
    return []


def _append(messages: list[dict[str, Any]], role: str, blocks: list[dict[str, Any]]) -> None:
    if blocks:
        messages.append({"role": role, "content": blocks})


def _merge_adjacent(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic wants one turn per role; consecutive blocks belong together."""
    out: list[dict[str, Any]] = []
    for message in messages:
        if out and out[-1]["role"] == message["role"]:
            out[-1]["content"].extend(message["content"])
        else:
            out.append({"role": message["role"], "content": list(message["content"])})
    return out


def _arguments_to_object(arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    if not arguments:
        return {}
    try:
        parsed = json.loads(str(arguments))
    except (TypeError, ValueError):
        return {"_raw": str(arguments)}
    return parsed if isinstance(parsed, dict) else {"_value": parsed}


def _tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text") or ""))
                elif block.get("type") == "image":
                    parts.append("[image]")
                else:
                    parts.append(json.dumps(block, ensure_ascii=False))
            else:
                parts.append(str(block))
        return "\n".join(part for part in parts if part)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _chat_id(value: Any) -> str:
    text = str(value or "")
    if text.startswith("chatcmpl-"):
        return text
    return f"chatcmpl-{text or uuid.uuid4().hex[:24]}"


def _message_id(value: Any) -> str:
    text = str(value or "")
    if text.startswith("msg_"):
        return text
    return f"msg_{text or uuid.uuid4().hex[:24]}"
