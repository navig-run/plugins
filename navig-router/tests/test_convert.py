"""Tool calls, images, stop reasons and usage translate in both directions."""

from __future__ import annotations

from navig_router import convert


def test_openai_request_to_anthropic_keeps_tools_and_tool_results():
    body = {
        "model": "navig/fast",
        "max_tokens": 100,
        "temperature": 0.2,
        "stop": ["END"],
        "messages": [
            {"role": "system", "content": "be terse"},
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "lookup", "arguments": '{"q": "x"}'},
            }]},
            {"role": "tool", "tool_call_id": "call_1", "content": "42"},
            {"role": "user", "content": "thanks"},
        ],
        "tools": [{"type": "function", "function": {
            "name": "lookup", "description": "d",
            "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
        }}],
        "tool_choice": {"type": "function", "function": {"name": "lookup"}},
    }
    payload = convert.openai_to_anthropic_request(body, "deepseek-chat")
    assert payload["model"] == "deepseek-chat"
    assert payload["system"] == "be terse"
    assert payload["max_tokens"] == 100
    assert payload["temperature"] == 0.2
    assert payload["stop_sequences"] == ["END"]
    assert payload["tools"][0]["name"] == "lookup"
    assert payload["tools"][0]["input_schema"]["properties"]["q"]["type"] == "string"
    assert payload["tool_choice"] == {"type": "tool", "name": "lookup"}

    assistant = payload["messages"][1]
    assert assistant["role"] == "assistant"
    tool_use = assistant["content"][0]
    assert tool_use == {"type": "tool_use", "id": "call_1", "name": "lookup",
                        "input": {"q": "x"}}
    # The tool_result and the following user text are one Anthropic turn.
    last = payload["messages"][2]
    assert last["role"] == "user"
    assert last["content"][0]["type"] == "tool_result"
    assert last["content"][0]["tool_use_id"] == "call_1"
    assert last["content"][1] == {"type": "text", "text": "thanks"}


def test_anthropic_request_to_openai_keeps_tools_and_tool_results():
    body = {
        "model": "navig/local",
        "max_tokens": 50,
        "system": [{"type": "text", "text": "sys"}],
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "calling"},
                {"type": "tool_use", "id": "toolu_1", "name": "lookup",
                 "input": {"q": "x"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1",
                 "content": [{"type": "text", "text": "42"}]},
                {"type": "text", "text": "and?"},
            ]},
        ],
        "tools": [{"name": "lookup", "description": "d",
                   "input_schema": {"type": "object"}}],
        "tool_choice": {"type": "any"},
    }
    payload = convert.anthropic_to_openai_request(body)
    assert payload["messages"][0] == {"role": "system", "content": "sys"}
    assert payload["messages"][1] == {"role": "user", "content": "hi"}
    assistant = payload["messages"][2]
    assert assistant["content"] == "calling"
    call = assistant["tool_calls"][0]
    assert call["id"] == "toolu_1"
    assert call["function"]["name"] == "lookup"
    assert "q" in call["function"]["arguments"]
    tool_message = payload["messages"][3]
    assert tool_message == {"role": "tool", "tool_call_id": "toolu_1", "content": "42"}
    assert payload["messages"][4] == {"role": "user", "content": "and?"}
    assert payload["tools"][0]["type"] == "function"
    assert payload["tool_choice"] == "required"


def test_anthropic_response_to_openai():
    response = {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-test-1",
        "content": [{"type": "text", "text": "calling"},
                    {"type": "tool_use", "id": "toolu_1", "name": "lookup",
                     "input": {"q": "x"}}],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 12, "output_tokens": 7},
    }
    out = convert.anthropic_to_openai_response(response, "navig/smart")
    assert out["object"] == "chat.completion"
    assert out["model"] == "navig/smart"
    choice = out["choices"][0]
    assert choice["message"]["content"] == "calling"
    assert choice["message"]["tool_calls"][0]["id"] == "toolu_1"
    assert choice["finish_reason"] == "tool_calls"
    assert out["usage"] == {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19}


def test_openai_response_to_anthropic():
    response = {
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "x",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "lookup", "arguments": '{"q": "x"}'},
            }]},
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                  "prompt_tokens_details": {"cached_tokens": 4}},
    }
    out = convert.openai_to_anthropic_response(response, "navig/fast")
    assert out["type"] == "message"
    assert out["role"] == "assistant"
    assert out["model"] == "navig/fast"
    block = out["content"][0]
    assert block["type"] == "tool_use"
    assert block["input"] == {"q": "x"}
    assert out["stop_reason"] == "tool_use"
    assert out["usage"]["input_tokens"] == 10
    assert out["usage"]["output_tokens"] == 5
    assert out["usage"]["cache_read_input_tokens"] == 4


def test_anthropic_stop_reasons_map_both_ways():
    for anthropic, openai in (
        ("end_turn", "stop"), ("max_tokens", "length"),
        ("tool_use", "tool_calls"), ("refusal", "content_filter"),
    ):
        out = convert.anthropic_to_openai_response(
            {"content": [{"type": "text", "text": "x"}], "stop_reason": anthropic}, "m")
        assert out["choices"][0]["finish_reason"] == openai


def test_a_data_url_image_survives_the_round_trip():
    body = {"model": "m", "messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        {"type": "text", "text": "what is this?"},
    ]}]}
    anthropic = convert.openai_to_anthropic_request(body, "claude-test-1")
    block = anthropic["messages"][0]["content"][0]
    assert block == {"type": "image",
                     "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
    back = convert.anthropic_to_openai_request(
        {"model": "m", "max_tokens": 10, "messages": [{
            "role": "user", "content": [block, {"type": "text", "text": "hi"}]}]})
    assert back["messages"][0]["content"][0]["image_url"]["url"].startswith("data:image/png")


def test_count_input_tokens_is_stable_and_positive():
    body = {"system": "sys", "messages": [{"role": "user", "content": "hello"}]}
    assert convert.count_input_tokens(body) > 0
    assert convert.count_input_tokens(body) == convert.count_input_tokens(body)
