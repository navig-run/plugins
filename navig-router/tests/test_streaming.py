"""SSE parsing and streaming translation in both directions."""

from __future__ import annotations

from conftest import make_registry, sse
from navig_router import convert
from navig_router.transport import ProviderHTTPError, parse_sse

ALPHA = "https://alpha.test/v1/chat/completions"
BETA = "https://beta.test/v1/chat/completions"
GAMMA = "https://gamma.test/v1/messages"

BODY = {"model": "t/fast", "messages": [{"role": "user", "content": "hi"}], "stream": True}


async def _collect(agen):
    return [item async for item in agen]


async def test_parse_sse_handles_events_comments_and_done():
    async def lines():
        yield "event: message_start"
        yield 'data: {"type":"message_start"}'
        yield ""
        yield ": keepalive"
        yield 'data: {"type":"content_block_delta",'
        yield 'data:  "index": 0}'
        yield ""
        yield "data: [DONE]"

    pairs = await _collect(parse_sse(lines()))
    assert pairs[0] == ("message_start", '{"type":"message_start"}')
    assert pairs[1] == (None, '{"type":"content_block_delta",\n"index": 0}')
    assert pairs[2] == (None, "[DONE]")


async def test_openai_stream_passthrough_rewrites_the_model(make_router, transport):
    transport.stream(ALPHA, [
        sse({"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "upstream",
             "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}),
        sse({"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "upstream",
             "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}]}),
        sse({"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "upstream",
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
        sse({"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "upstream",
             "choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": 3,
                                      "total_tokens": 11}}),
        sse("[DONE]"),
    ])
    router = make_router()
    chunks = await _collect(router.stream(BODY))
    assert [chunk["choices"][0]["delta"].get("content") for chunk in chunks
            if chunk.get("choices")] == [None, "hi", None]
    assert all(chunk["model"] == "t/fast" for chunk in chunks)
    assert chunks[-1]["usage"]["completion_tokens"] == 3
    log = router.stats.recent(1)[0]
    assert log["provider"] == "alpha"
    assert log["prompt_tokens"] == 8
    assert log["completion_tokens"] == 3
    assert log["estimated"] is False


async def test_anthropic_stream_becomes_openai_chunks(make_router, transport):
    transport.stream(GAMMA, [
        sse({"type": "message_start", "message": {
            "id": "msg_1", "usage": {"input_tokens": 11, "output_tokens": 0}}},
            event="message_start"),
        sse({"type": "content_block_start", "index": 0, "content_block": {
            "type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {}}},
            event="content_block_start"),
        sse({"type": "content_block_delta", "index": 0, "delta": {
            "type": "input_json_delta", "partial_json": '{"q":'}},
            event="content_block_delta"),
        sse({"type": "content_block_delta", "index": 0, "delta": {
            "type": "input_json_delta", "partial_json": '"x"}'}},
            event="content_block_delta"),
        sse({"type": "message_delta", "delta": {"stop_reason": "tool_use"},
             "usage": {"output_tokens": 5}}, event="message_delta"),
        sse({"type": "message_stop"}, event="message_stop"),
    ])
    router = make_router()
    chunks = await _collect(router.stream({**BODY, "model": "t/smart"}))
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant"}
    tool_start = next(chunk for chunk in chunks
                      if chunk.get("choices") and chunk["choices"][0]["delta"].get("tool_calls"))
    assert tool_start["choices"][0]["delta"]["tool_calls"][0]["function"]["name"] == "lookup"
    finish = next(chunk for chunk in chunks
                  if chunk.get("choices") and chunk["choices"][0]["finish_reason"])
    assert finish["choices"][0]["finish_reason"] == "tool_calls"
    assert finish["usage"]["completion_tokens"] == 5
    log = router.stats.recent(1)[0]
    assert log["prompt_tokens"] == 11
    assert log["completion_tokens"] == 5


async def test_canonical_chunks_become_anthropic_events():
    async def chunks():
        yield {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "t/fast",
               "choices": [{"index": 0, "delta": {"role": "assistant"},
                            "finish_reason": None}]}
        yield {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "t/fast",
               "choices": [{"index": 0, "delta": {"content": "Hello"},
                            "finish_reason": None}]}
        yield {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "t/fast",
               "choices": [{"index": 0, "delta": {"tool_calls": [{
                   "index": 0, "id": "call_1", "type": "function",
                   "function": {"name": "lookup", "arguments": '{"q":'}}]},
                   "finish_reason": None}]}
        yield {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "t/fast",
               "choices": [{"index": 0, "delta": {"tool_calls": [{
                   "index": 0, "function": {"arguments": '"x"}'}}]}, "finish_reason": None}]}
        yield {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "t/fast",
               "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}
        yield {"id": "chatcmpl-1", "object": "chat.completion.chunk", "model": "t/fast",
               "choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4,
                                        "total_tokens": 13}}

    events = await _collect(convert.canonical_to_anthropic_events(chunks(), "t/fast",
                                                                  input_tokens=9))
    names = [name for name, _ in events]
    assert names[0] == "message_start"
    assert names[1] == "content_block_start"
    assert names[2] == "content_block_delta"
    assert "content_block_stop" in names
    assert names[-2] == "message_delta"
    assert names[-1] == "message_stop"
    assert any(name == "content_block_start" and payload["content_block"]["type"] == "tool_use"
               for name, payload in events)
    delta = dict(events[-2][1])
    assert delta["delta"]["stop_reason"] == "tool_use"
    assert delta["usage"]["output_tokens"] == 4
    start = events[0][1]
    assert start["message"]["model"] == "t/fast"
    assert start["message"]["usage"]["input_tokens"] == 9


async def test_streaming_fails_over_before_the_first_token(make_router, transport):
    transport.stream(ALPHA, ProviderHTTPError(500, "down", code="server_error"))
    transport.stream(BETA, [
        sse({"id": "chatcmpl-2", "object": "chat.completion.chunk", "model": "upstream",
             "choices": [{"index": 0, "delta": {"content": "from beta"},
                          "finish_reason": None}]}),
        sse({"id": "chatcmpl-2", "object": "chat.completion.chunk", "model": "upstream",
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
        sse("[DONE]"),
    ])
    router = make_router(make_registry(retries=0))
    chunks = await _collect(router.stream(BODY))
    assert chunks[0]["choices"][0]["delta"]["content"] == "from beta"
    log = router.stats.recent(1)[0]
    assert log["provider"] == "beta"
    assert log["attempts"] == 2


async def test_streaming_without_provider_usage_is_marked_estimated(make_router, transport):
    transport.stream(ALPHA, [
        sse({"id": "chatcmpl-3", "object": "chat.completion.chunk", "model": "upstream",
             "choices": [{"index": 0, "delta": {"content": "estimated text"},
                          "finish_reason": None}]}),
        sse({"id": "chatcmpl-3", "object": "chat.completion.chunk", "model": "upstream",
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
        sse("[DONE]"),
    ])
    router = make_router()
    await _collect(router.stream(BODY))
    log = router.stats.recent(1)[0]
    assert log["estimated"] is True
    assert log["completion_tokens"] > 0
    assert log["prompt_tokens"] > 0
