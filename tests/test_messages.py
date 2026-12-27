"""
POST /v1/messages end to end, with only the provider's network mocked: what a client of
Anthropic's API sends must reach an OpenAI-shaped provider intact, and the answer must come
back as Anthropic's API would have sent it.
"""

import json

import httpx
import pytest

from core.key_manager import key_manager
from gateway import completions, limits
from gateway.errors import GatewayError
from tests.conftest import TEST_ADMIN_TOKEN, TEST_CLIENT_TOKEN
from tests.test_streaming import ANTHROPIC_START, USAGE, Upstream, _chunk, serve  # noqa: F401

HI = [{"role": "user", "content": "hi"}]
BODY = {"model": "m", "max_tokens": 100, "messages": HI}
TOOL = {"name": "weather", "description": "Look it up", "input_schema": {"type": "object"}}


def _reply(message=None, finish="stop", usage=USAGE):
    return httpx.Response(200, json={
        "id": "c1", "model": "m-1", "usage": usage,
        "choices": [{"message": message or {"content": "hello"}, "finish_reason": finish}]})


def _call(id, arguments, **extra):
    return {"id": id, "type": "function",
            "function": {"name": "weather", "arguments": arguments}, **extra}


@pytest.fixture(autouse=True)
def no_cache(monkeypatch):
    async def miss(*args):
        return None, -1.0
    monkeypatch.setattr(completions.cache, "get_cached_response", miss)
    monkeypatch.setattr(completions.cache, "set_cached_response", miss)


async def _exchange(client, serve, reply=None, **body):  # noqa: F811
    """Returns (what the provider was sent, the HTTP response)."""
    await key_manager.add_key("groq", "k")
    requests = serve(reply or _reply())
    response = await client.post("/v1/messages", json={**BODY, **body})
    return json.loads(requests[0].content) if requests else None, response


def _assert_error(response, status, kind):
    body = response.json()
    assert (response.status_code, body["type"], body["error"]["type"]) == (status, "error", kind)
    assert body["error"]["message"]
    assert body["request_id"] == response.headers["request-id"]
    return body["error"]["message"]


# --- request and response -----------------------------------------------------

@pytest.mark.asyncio
async def test_plain_request_and_response(client_scope_client, serve):  # noqa: F811
    sent, response = await _exchange(
        client_scope_client, serve,
        _reply(usage={**USAGE, "prompt_tokens_details": {"cached_tokens": 2}}),
        system=[{"type": "text", "text": "Be", "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": "brief"}],
        messages=[*HI, {"role": "system", "content": "Mid-conversation, as Claude Code sends"}],
        temperature=0.5, top_p=0.9, stop_sequences=["END"], metadata={"user_id": "u" * 65},
        # Tuning that OpenAI cannot express; Claude Code sends all of it.
        thinking={"type": "adaptive"}, top_k=5, context_management={"edits": []},
        output_config={"effort": "high"},
    )
    user = sent.pop("user")
    assert len(user) == 64 and user != "u" * 64
    assert sent == {
        "model": "m", "max_tokens": 100, "temperature": 0.5, "top_p": 0.9, "stop": ["END"],
        "messages": [{"role": "system", "content": "Be\n\nbrief"},
                     {"role": "user", "content": "hi"},
                     {"role": "system", "content": "Mid-conversation, as Claude Code sends"}],
    }
    body = response.json()
    assert body.pop("id").startswith("msg_")
    assert body == {
        "type": "message", "role": "assistant", "model": "m-1", "stop_reason": "end_turn",
        "stop_sequence": None, "content": [{"type": "text", "text": "hello"}],
        "usage": {"input_tokens": 3, "output_tokens": 3,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 2},
    }


@pytest.mark.asyncio
async def test_tool_round_trip(client_scope_client, serve):  # noqa: F811
    """The provider's calls go out as tool_use, and come back as the same calls with results."""
    signature = {"google": {"thought_signature": "abc+/="}}
    calls = [_call("a", '{"city": "Oslo"}', extra_content=signature), _call("b", "")]
    sent, response = await _exchange(
        client_scope_client, serve,
        # "stop" after calling tools, as some providers say.
        _reply({"content": "Checking", "tool_calls": calls}, finish="stop"),
        tools=[TOOL], tool_choice={"type": "any", "disable_parallel_tool_use": True},
    )
    assert sent["tools"] == [{"type": "function", "function": {
        "name": "weather", "description": "Look it up", "parameters": {"type": "object"}}}]
    assert (sent["tool_choice"], sent["parallel_tool_calls"]) == ("required", False)

    answer = response.json()
    assert answer["stop_reason"] == "tool_use"
    text, first, second = answer["content"]
    assert text == {"type": "text", "text": "Checking"}
    assert (first["name"], first["input"], second["input"]) == ("weather", {"city": "Oslo"}, {})

    image = {"type": "base64", "media_type": "image/png", "data": "AAAA"}
    requests = serve(_reply())
    response = await client_scope_client.post("/v1/messages", json={**BODY, "tools": [TOOL], "messages": [
        *HI,
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "hmm", "signature": "s"},
            {"type": "redacted_thinking", "data": "x"}, *answer["content"]]},
        {"role": "user", "content": [
            {"type": "text", "text": "Go on"},
            {"type": "tool_result", "tool_use_id": first["id"], "content": [
                {"type": "text", "text": "sunny"}, {"type": "image", "source": image}]},
            {"type": "tool_result", "tool_use_id": second["id"], "is_error": True,
             "content": "no city"},
            {"type": "image", "source": {"type": "url", "url": "https://x.test/i.png"}},
        ]},
    ]})
    assert response.status_code == 200
    _, assistant, result_a, result_b, user = json.loads(requests[0].content)["messages"]
    assert assistant["content"] == "Checking"
    assert assistant["tool_calls"] == [calls[0], _call("b", "{}")]
    assert (result_a["role"], result_a["tool_call_id"]) == ("tool", "a")
    assert result_a["content"].startswith("sunny")
    assert result_b == {"role": "tool", "tool_call_id": "b", "content": "Error: no city"}
    assert user["role"] == "user"
    assert [p.get("text") or p["image_url"]["url"] for p in user["content"]] == [
        "Go on", "Images returned by tool call a:", "data:image/png;base64,AAAA",
        "https://x.test/i.png"]


@pytest.mark.asyncio
@pytest.mark.parametrize("choice, expected", [
    ({"type": "auto"}, "auto"),
    ({"type": "none"}, "none"),
    ({"type": "tool", "name": "weather"},
     {"type": "function", "function": {"name": "weather"}}),
])
async def test_tool_choice(client_scope_client, serve, choice, expected):  # noqa: F811
    sent, _ = await _exchange(client_scope_client, serve, tools=[TOOL], tool_choice=choice)
    assert sent["tool_choice"] == expected


@pytest.mark.asyncio
async def test_output_schema_is_not_dropped(client_scope_client, serve):  # noqa: F811
    sent, _ = await _exchange(client_scope_client, serve, output_config={
        "format": {"type": "json_schema", "schema": {"type": "object"}}})
    assert sent["response_format"]["json_schema"]["schema"] == {"type": "object"}


@pytest.mark.asyncio
@pytest.mark.parametrize("finish, arguments, stop_reason", [
    ("length", '{"city": "Os', "max_tokens"),  # the unfinished call must not be run
    ("content_filter", None, "refusal"),
])
async def test_unfinished_answers(client_scope_client, serve, finish, arguments, stop_reason):  # noqa: F811
    message = {"content": "part"}
    if arguments:
        message["tool_calls"] = [_call("a", arguments)]
    _, response = await _exchange(client_scope_client, serve, _reply(message, finish))
    assert response.json()["stop_reason"] == stop_reason
    assert response.json()["content"] == [{"type": "text", "text": "part"}]


@pytest.mark.asyncio
async def test_anthropic_behind_the_endpoint(client_scope_client, serve):  # noqa: F811
    await key_manager.add_key("anthropic", "k")
    requests = serve(httpx.Response(200, json={
        "id": "msg_1", "model": "claude-x", "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "t1", "name": "weather", "input": {"a": 1}}],
        "usage": {"input_tokens": 4, "output_tokens": 2}}))
    response = await client_scope_client.post(
        "/v1/messages", json={**BODY, "provider": "anthropic", "system": "S", "tools": [TOOL]})
    sent = json.loads(requests[0].content)
    assert sent["system"] == [{"type": "text", "text": "S"}]
    assert sent["tools"] == [TOOL]
    assert response.json()["content"] == [
        {"type": "tool_use", "id": "t1", "name": "weather", "input": {"a": 1}}]


# --- errors -------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("body, mentions", [
    ({"max_tokens": None}, "max_tokens"),
    ({"messages": []}, "messages"),
    ({"messages": [{"role": "user", "content": [{"type": "document", "source": {}}]}]}, "document"),
    ({"messages": [{"role": "user", "content": [{"type": "text"}]}]}, "text"),
    ({"messages": [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "a", "content": [{"type": "document"}]}]}]}, "document"),
    ({"messages": [{"role": "assistant", "content": [{"type": "server_tool_use"}]}]}, "server_tool_use"),
    ({"tools": [{"type": "web_search_20250305", "name": "web_search"}]}, "web_search"),
    ({"mcp_servers": [{"type": "url"}]}, "mcp_servers"),
])
async def test_unusable_requests_are_refused(client_scope_client, serve, body, mentions):  # noqa: F811
    sent, response = await _exchange(client_scope_client, serve, **body)
    assert sent is None
    assert mentions in _assert_error(response, 400, "invalid_request_error")


@pytest.mark.asyncio
@pytest.mark.parametrize("upstream, status, kind", [
    (httpx.Response(400, json={"error": {"message": "bad schema"}}), 400, "invalid_request_error"),
    (httpx.Response(404, json={"error": {"message": "no such model"}}), 404, "not_found_error"),
    (httpx.Response(500), 502, "api_error"),
    (_reply({"tool_calls": [_call("a", "{oops")]}, "tool_calls"), 502, "api_error"),
])
async def test_provider_errors(client_scope_client, serve, upstream, status, kind):  # noqa: F811
    _, response = await _exchange(client_scope_client, serve, upstream)
    _assert_error(response, status, kind)


@pytest.mark.asyncio
async def test_rate_limit_keeps_retry_after(client_scope_client, serve, monkeypatch):  # noqa: F811
    async def refuse(caller, request):
        raise GatewayError(429, "Slow down", "rate_limit_exceeded", {"Retry-After": "7"})
    monkeypatch.setattr(limits, "check", refuse)
    sent, response = await _exchange(client_scope_client, serve)
    assert sent is None
    assert _assert_error(response, 429, "rate_limit_error") == "Slow down"
    assert response.headers["Retry-After"] == "7"


@pytest.mark.asyncio
async def test_authentication(raw_client, serve):  # noqa: F811
    await key_manager.add_key("groq", "k")
    serve(_reply())

    async def post(**headers):
        headers = {name.replace("_", "-"): value for name, value in headers.items()}
        return await raw_client.post("/v1/messages", json=BODY, headers=headers)

    _assert_error(await post(), 401, "authentication_error")
    _assert_error(await post(x_api_key="wrong"), 403, "permission_error")
    # Authorization wins, so a good key cannot rescue a bad header.
    _assert_error(
        await post(authorization="Bearer wrong", x_api_key=TEST_CLIENT_TOKEN),
        403, "permission_error")
    assert (await post(x_api_key=TEST_CLIENT_TOKEN)).status_code == 200
    admin = await raw_client.get("/admin/keys", headers={"x-api-key": TEST_ADMIN_TOKEN})
    assert admin.status_code == 401
    assert "detail" in admin.json()  # the Anthropic shape stays on its own path


# --- streaming ----------------------------------------------------------------

def _tools(*calls, finish=None):
    return _chunk({"tool_calls": list(calls)}, finish)


def _part(index, arguments, id=None):
    call = {"index": index, "function": {"arguments": arguments}}
    if id:
        call |= {"id": id, "type": "function"}
        call["function"]["name"] = f"fn_{id}"
    return call


async def _stream(client, serve, upstream, provider="groq"):  # noqa: F811
    await key_manager.add_key(provider, "k")
    requests = serve(upstream)
    response = await client.post(
        "/v1/messages", json={**BODY, "stream": True, "provider": provider, "tools": [TOOL]})
    assert response.headers["content-type"].startswith("text/event-stream")
    events = []
    for event in response.text.strip().split("\n\n"):
        kind, data = event.split("\n")
        events.append(json.loads(data.removeprefix("data: ")))
        assert kind == f"event: {events[-1]['type']}"
    return json.loads(requests[0].content), events


def _assemble(events):
    """Build the message as Anthropic's SDK does, checking the protocol on the way."""
    assert events[0]["type"] == "message_start" and events[0]["message"]["content"] == []
    blocks, is_open = [], False
    for event in events[1:]:
        kind = event["type"]
        if kind == "content_block_start":
            assert not is_open and event["index"] == len(blocks)
            is_open = True
            blocks.append({**event["content_block"], "json": ""})
        elif kind == "content_block_delta":
            assert is_open and event["index"] == len(blocks) - 1
            if event["delta"]["type"] == "text_delta":
                blocks[-1]["text"] += event["delta"]["text"]
            else:
                blocks[-1]["json"] += event["delta"]["partial_json"]
        elif kind == "content_block_stop":
            assert is_open and event["index"] == len(blocks) - 1
            is_open = False
    return [b["text"] if b["type"] == "text" else (b["id"], b["name"], b["json"]) for b in blocks], is_open


@pytest.mark.asyncio
async def test_text_stream_is_the_exact_event_sequence(client_scope_client, serve):  # noqa: F811
    sent, events = await _stream(client_scope_client, serve, Upstream(
        _chunk({"role": "assistant", "content": ""}), _chunk({"content": "Hel"}),
        _chunk({"content": "lo"}), _chunk(finish="length"),
        {**_chunk(), "choices": [], "usage": USAGE}))
    assert sent["stream_options"] == {"include_usage": True}
    assert [e["type"] for e in events] == [
        "message_start", "content_block_start", "content_block_delta", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop"]
    assert events[-2]["delta"] == {"stop_reason": "max_tokens", "stop_sequence": None}
    assert (events[-2]["usage"]["input_tokens"], events[-2]["usage"]["output_tokens"]) == (5, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("chunks", [
    # Arguments of two calls interleaved, then text after them.
    [_tools(_part(0, "", "a")), _tools(_part(1, "", "b"), _part(0, '{"x":')),
     _tools(_part(1, '{"y":')), _tools(_part(0, "1}")), _tools(_part(1, "2}")),
     _chunk({"content": "bye"}, "tool_calls")],
    # Gemini: whole calls that all claim index 0.
    [_tools(_part(0, '{"x":1}', "a")), _tools(_part(0, '{"y":2}', "b")),
     _chunk({"content": "bye"}, "stop")],
], ids=["interleaved", "same_index"])
async def test_parallel_tool_calls_become_separate_blocks(client_scope_client, serve, chunks):  # noqa: F811
    _, events = await _stream(
        client_scope_client, serve, Upstream(_chunk({"content": "Hi"}), *chunks))
    blocks, is_open = _assemble(events)
    assert blocks == ["Hi", ("a", "fn_a", '{"x":1}'), ("b", "fn_b", '{"y":2}'), "bye"]
    assert not is_open
    assert events[-2]["delta"]["stop_reason"] == "tool_use"
    assert events[-1]["type"] == "message_stop"


@pytest.mark.asyncio
async def test_anthropic_stream_survives_both_translations(client_scope_client, serve):  # noqa: F811
    _, events = await _stream(client_scope_client, serve, Upstream(
        ANTHROPIC_START,
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "tool_use", "id": "t1", "name": "weather", "input": {}}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "input_json_delta", "partial_json": '{"a":1}'}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
         "usage": {"output_tokens": 15}},
        {"type": "message_stop"}, done=False), provider="anthropic")
    assert _assemble(events) == ([("t1", "weather", '{"a":1}')], False)
    assert events[0]["message"]["model"] == "claude-x"
    assert events[-2]["usage"]["input_tokens"] == 25


@pytest.mark.asyncio
async def test_failure_mid_stream_is_an_error_event(client_scope_client, serve):  # noqa: F811
    upstream = Upstream(_chunk({"content": "Hel"}), httpx.ReadError("reset"))
    _, events = await _stream(client_scope_client, serve, upstream)
    assert [e["type"] for e in events] == [
        "message_start", "content_block_start", "content_block_delta", "error"]
    assert events[-1]["error"]["type"] == "api_error"
    assert upstream.closed


# --- count_tokens -------------------------------------------------------------

@pytest.mark.asyncio
async def test_count_tokens(client_scope_client):
    async def count(**body):
        response = await client_scope_client.post(
            "/v1/messages/count_tokens", json={"model": "m", "messages": HI, **body})
        assert response.status_code == 200
        return response.json()["input_tokens"]

    small = await count()
    assert await count(system="x" * 4000) - small in (999, 1000, 1001)
    assert await count(tools=[TOOL]) > small
    # An image costs what images cost, not the length of its base64.
    image = {"type": "base64", "media_type": "image/png", "data": "A" * 400_000}
    assert await count(messages=[{"role": "user", "content": [
        {"type": "image", "source": image}]}]) < 5000
