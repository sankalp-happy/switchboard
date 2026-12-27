"""
What a coding agent needs from /v1/chat/completions: tools, tool results, content
parts and max_tokens reach the provider, and tool calls come back.

Only the network is mocked (the `mock_upstream` fixture), so each test checks the
exact JSON a provider would receive.
"""

import json

import httpx
import pytest
from unittest.mock import AsyncMock, patch

from cache.redis_client import RedisCache
from core.key_manager import key_manager
from core.schemas import ChatCompletionRequest

TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Weather for a city",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    },
}
TOOL_CALLS = [
    {"id": f"call_{city}", "type": "function",
     "function": {"name": "get_weather", "arguments": json.dumps({"city": city})}}
    for city in ("Oslo", "Rome")
]
# One full agent turn: system prompt, content parts, null content, two tool results.
AGENT_MESSAGES = [
    {"role": "system", "content": "Be brief."},
    {"role": "user", "content": [
        {"type": "text", "text": "Compare these."},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGk="}},
        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
    ]},
    {"role": "assistant", "content": None, "tool_calls": TOOL_CALLS},
    {"role": "tool", "tool_call_id": "call_Oslo", "content": "5C"},
    {"role": "tool", "tool_call_id": "call_Rome", "content": "15C"},
]
USER = [{"role": "user", "content": "hi"}]


def _openai_reply(**message):
    return {
        "id": "cmpl-1", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", **message},
                     "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
    }


def _anthropic_reply(content=({"type": "text", "text": "hello"},), stop_reason="end_turn"):
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-x",
        "content": list(content), "stop_reason": stop_reason,
        "usage": {"input_tokens": 5, "cache_read_input_tokens": 100, "output_tokens": 3},
    }


@pytest.fixture
def send(client_scope_client, mock_upstream):
    """Post `body` for `provider`; returns (gateway response, bodies the provider received)."""
    async def _send(provider, body, reply, status=200):
        received = []

        def upstream(request):
            received.append(json.loads(request.content))
            return httpx.Response(status, json=reply)

        mock_upstream(upstream)
        await key_manager.add_key(provider, "test-key", "k")
        resp = await client_scope_client.post(
            "/v1/chat/completions", json={"model": "m", "provider": provider, **body}
        )
        return resp, received
    return _send


# --- Groq and Google: passed through ------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["groq", "google"])
async def test_openai_compatible_request_is_forwarded_unchanged(send, provider):
    body = {
        "messages": AGENT_MESSAGES, "tools": [TOOL], "tool_choice": "auto", "max_tokens": 500,
        "parallel_tool_calls": False, "stop": ["END"], "seed": 7, "some_new_parameter": {"a": 1},
    }
    resp, received = await send(provider, body, _openai_reply(content="ok"))

    assert resp.status_code == 200
    assert resp.headers["X-Provider"] == provider
    assert received == [{"model": "m", **body}]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["groq", "google"])
async def test_openai_compatible_tool_calls_are_returned(send, provider):
    # Vendor extras inside a tool call must survive, because the caller sends them back.
    calls = [{**TOOL_CALLS[0], "extra_content": {"google": {"thought_signature": "sig"}}}]
    resp, _ = await send(
        provider, {"messages": USER, "tools": [TOOL]}, _openai_reply(tool_calls=calls)
    )
    choice = resp.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    # Exact: no `tool_call_id: null` for the caller to echo into its next request.
    assert choice["message"] == {"role": "assistant", "content": None, "tool_calls": calls}


# --- Anthropic: translated ----------------------------------------------------

@pytest.mark.asyncio
async def test_anthropic_request_translation(send):
    resp, received = await send(
        "anthropic",
        {
            "messages": AGENT_MESSAGES, "tools": [TOOL], "tool_choice": "required",
            "parallel_tool_calls": False, "max_tokens": 5000, "stop": "END", "n": 1,
        },
        _anthropic_reply(),
    )
    assert resp.status_code == 200
    assert received == [{
        "model": "m",
        "max_tokens": 5000,
        "system": [{"type": "text", "text": "Be brief."}],
        "stop_sequences": ["END"],
        "tools": [{
            "name": "get_weather",
            "description": "Weather for a city",
            "input_schema": TOOL["function"]["parameters"],
        }],
        "tool_choice": {"type": "any", "disable_parallel_tool_use": True},
        "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "Compare these."},
                {"type": "image", "source": {
                    "type": "base64", "media_type": "image/png", "data": "aGk="}},
                {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}},
            ]},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "call_Oslo", "name": "get_weather",
                 "input": {"city": "Oslo"}},
                {"type": "tool_use", "id": "call_Rome", "name": "get_weather",
                 "input": {"city": "Rome"}},
            ]},
            # Both results in one user message, as Anthropic requires.
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call_Oslo",
                 "content": [{"type": "text", "text": "5C"}]},
                {"type": "tool_result", "tool_use_id": "call_Rome",
                 "content": [{"type": "text", "text": "15C"}]},
            ]},
        ],
    }]


@pytest.mark.asyncio
async def test_anthropic_defaults_add_no_sampling_parameters(send):
    """Current Claude models reject temperature < 1, so an unset one must stay unset."""
    _, received = await send("anthropic", {"messages": USER}, _anthropic_reply())
    assert set(received[0]) == {"model", "messages", "max_tokens"}
    assert received[0]["max_tokens"] > 1024


@pytest.mark.asyncio
@pytest.mark.parametrize("choice, expected", [
    ("auto", {"type": "auto"}),
    ("none", {"type": "none"}),
    ({"type": "function", "function": {"name": "get_weather"}},
     {"type": "tool", "name": "get_weather"}),
])
async def test_anthropic_tool_choice(send, choice, expected):
    _, received = await send(
        "anthropic", {"messages": USER, "tools": [TOOL], "tool_choice": choice}, _anthropic_reply()
    )
    assert received[0]["tool_choice"] == expected


@pytest.mark.asyncio
async def test_anthropic_reads_every_content_block(send):
    """The answer used to be lost whenever the first block was not the text."""
    resp, _ = await send(
        "anthropic",
        {"messages": USER, "tools": [TOOL]},
        _anthropic_reply(
            [
                {"type": "thinking", "thinking": "", "signature": "s"},
                {"type": "text", "text": "Let me "},
                {"type": "text", "text": "check."},
                {"type": "tool_use", "id": "toolu_1", "name": "get_weather",
                 "input": {"city": "Oslo"}},
            ],
            stop_reason="tool_use",
        ),
    )
    body = resp.json()
    assert body["choices"] == [{
        "index": 0,
        "finish_reason": "tool_calls",
        "message": {
            "role": "assistant",
            "content": "Let me check.",
            "tool_calls": [{"id": "toolu_1", "type": "function", "function": {
                "name": "get_weather", "arguments": '{"city": "Oslo"}'}}],
        },
    }]
    assert body["usage"] == {"prompt_tokens": 105, "completion_tokens": 3, "total_tokens": 108}


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason, expected", [
    ("end_turn", "stop"), ("max_tokens", "length"), ("refusal", "content_filter"),
])
async def test_anthropic_stop_reasons(send, stop_reason, expected):
    resp, _ = await send(
        "anthropic", {"messages": USER}, _anthropic_reply(stop_reason=stop_reason)
    )
    assert resp.json()["choices"][0]["finish_reason"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("extra, param", [
    ({"seed": 7}, "seed"),
    ({"n": 2}, "n"),
    ({"response_format": {"type": "json_object"}}, "response_format"),
    ({"tools": [{"type": "custom"}]}, "tools"),
    ({"messages": [{"role": "user", "content": [{"type": "input_audio"}]}]}, "messages"),
    ({"messages": [{"role": "function", "name": "f", "content": "x"}]}, "messages"),
])
async def test_anthropic_rejects_what_it_cannot_translate(send, extra, param):
    """An error, never a silent drop, and no quota spent."""
    resp, received = await send("anthropic", {"messages": USER, **extra}, _anthropic_reply())
    assert resp.status_code == 400
    error = resp.json()["error"]
    assert (error["type"], error["param"]) == ("unsupported_parameter", param)
    assert received == []


# --- errors and cache ---------------------------------------------------------

@pytest.mark.asyncio
async def test_provider_rejection_reaches_the_caller(send):
    """Parameters are forwarded unchecked, so the provider's own message must get back."""
    upstream_error = {"message": "logprobs is not supported", "type": "invalid_request_error"}
    resp, received = await send(
        "groq", {"messages": USER, "logprobs": True}, {"error": upstream_error}, status=400
    )
    assert resp.status_code == 400
    assert resp.json() == {"error": upstream_error}
    assert len(received) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"messages": USER, "tools": [TOOL]},
    {"messages": AGENT_MESSAGES},
    {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]},
], ids=["tools", "tool_results", "content_parts"])
async def test_cache_is_bypassed_for_tools_and_content_parts(body):
    cache = RedisCache()
    cache.redis_client = AsyncMock()
    request = ChatCompletionRequest(model="m", **body)

    with patch.object(RedisCache, "_get_embedding") as embed:
        assert await cache.get_cached_response(request) == (None, -1.0)
        await cache.set_cached_response(request, None)

    embed.assert_not_called()
    assert cache.redis_client.mock_calls == []
