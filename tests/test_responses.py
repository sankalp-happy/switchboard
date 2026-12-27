"""
POST /v1/responses end to end, with only the provider's network mocked: what a client of
OpenAI's Responses API sends must reach a chat provider intact, and the answer must come back
as the Responses API would have sent it.
"""

import json

import httpx
import pytest

from core.key_manager import key_manager
from gateway.auth import Caller, require_client
from gateway.main import app
from tests.test_messages import _call, _part, _reply, _tools
from tests.test_streaming import USAGE, Upstream, _chunk, serve  # noqa: F401

TOOL = {"type": "function", "name": "weather", "description": "Look it up", "strict": True,
        "parameters": {"type": "object"}}


async def _exchange(client, serve, reply=None, provider="groq", **body):  # noqa: F811
    """Returns (what the provider was sent, the HTTP response)."""
    await key_manager.add_key(provider, "k")
    requests = serve(reply or _reply())
    response = await client.post(
        "/v1/responses", json={"model": "m", "input": "hi", "provider": provider, **body})
    return json.loads(requests[0].content) if requests else None, response


def _assert_error(response, status, param=None):
    error = response.json()["error"]
    assert (response.status_code, error.get("param")) == (status, param), error
    assert error["message"] and error["type"] and response.headers["x-request-id"]
    return error["message"]


# --- request and response -----------------------------------------------------

@pytest.mark.asyncio
async def test_plain_request_and_response(client_scope_client, serve):  # noqa: F811
    schema = {"type": "json_schema", "name": "out", "strict": True, "schema": {"type": "object"}}
    sent, response = await _exchange(
        client_scope_client, serve,
        _reply(usage={**USAGE, "prompt_tokens_details": {"cached_tokens": 2},
                      "completion_tokens_details": {"reasoning_tokens": 1}}),
        instructions="Be brief", temperature=0.5, top_p=0.9, max_output_tokens=50, user="u",
        reasoning={"effort": "low", "summary": "auto"}, text={"format": schema, "verbosity": "low"},
        metadata={"a": "b"}, store=True, tool_choice="auto", parallel_tool_calls=True,
        # Harmless: tuning, billing, and what asks for something that is not there.
        include=["reasoning.encrypted_content"], truncation="auto", prompt_cache_key="x",
        background=False, previous_response_id=None, some_new_field=1,
    )
    assert sent == {
        "model": "m", "max_tokens": 50, "temperature": 0.5, "top_p": 0.9, "user": "u",
        "reasoning_effort": "low",
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "out", "strict": True, "schema": {"type": "object"}}},
        "messages": [{"role": "system", "content": "Be brief"}, {"role": "user", "content": "hi"}],
    }
    body = response.json()
    assert body["id"].startswith("resp_") and body["output"][0].pop("id").startswith("msg_")
    assert body["output"] == [{
        "type": "message", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": "hello", "annotations": [], "logprobs": []}]}]
    assert (body["object"], body["status"], body["model"]) == ("response", "completed", "m-1")
    assert (body["store"], body["metadata"], body["text"]["format"]) == (False, {"a": "b"}, schema)
    assert body["usage"] == {
        "input_tokens": 5, "input_tokens_details": {"cached_tokens": 2, "cache_write_tokens": 0},
        "output_tokens": 3, "output_tokens_details": {"reasoning_tokens": 1}, "total_tokens": 8}


@pytest.mark.asyncio
async def test_tool_round_trip(client_scope_client, serve):  # noqa: F811
    """The provider's calls come back from the client as the same calls, with results."""
    signature = {"google": {"thought_signature": "abc+/="}}
    calls = [_call("a", '{"city": "Oslo"}', extra_content=signature), _call("b", "")]
    sent, response = await _exchange(
        client_scope_client, serve, _reply({"content": "Checking", "tool_calls": calls}),
        tools=[TOOL], tool_choice={"type": "function", "name": "weather"},
        parallel_tool_calls=False)
    function = {k: v for k, v in TOOL.items() if k != "type"}
    assert sent["tools"] == [{"type": "function", "function": function}]
    assert sent["tool_choice"] == {"type": "function", "function": {"name": "weather"}}
    assert sent["parallel_tool_calls"] is False

    output = response.json()["output"]
    assert [i["type"] for i in output] == ["message", "function_call", "function_call"]
    assert [i["arguments"] for i in output[1:]] == ['{"city": "Oslo"}', "{}"]

    image = {"type": "input_image", "detail": "auto", "image_url": "data:image/png;base64,AAAA"}
    sent, response = await _exchange(client_scope_client, serve, tools=[TOOL], input=[
        {"role": "developer", "content": "Be kind"},
        {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "Look"}, {**image, "detail": "low"}]},
        {"type": "reasoning", "id": "rs_1", "summary": []}, *output,
        {"type": "function_call_output", "call_id": output[1]["call_id"], "output": [
            {"type": "input_text", "text": "sunny"}, image]},
        {"type": "function_call_output", "call_id": output[2]["call_id"], "output": "no city"},
        {"role": "user", "content": "Go on"},
    ])
    assert response.status_code == 200
    url = {"url": image["image_url"]}
    assert sent["messages"] == [
        {"role": "system", "content": "Be kind"},
        {"role": "user", "content": [
            {"type": "text", "text": "Look"},
            {"type": "image_url", "image_url": {**url, "detail": "low"}}]},
        {"role": "assistant", "content": "Checking", "tool_calls": [calls[0], _call("b", "{}")]},
        {"role": "tool", "tool_call_id": "a",
         "content": "sunny\n\n[1 image(s) in the next user message]"},
        {"role": "tool", "tool_call_id": "b", "content": "no city"},
        {"role": "user", "content": [
            {"type": "text", "text": "Images returned by tool call a:"},
            {"type": "image_url", "image_url": url}]},
        {"role": "user", "content": "Go on"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("finish, reason", [
    ("length", "max_output_tokens"), ("content_filter", "content_filter")])
async def test_unfinished_answers(client_scope_client, serve, finish, reason):  # noqa: F811
    message = {"content": "part", "tool_calls": [_call("a", '{"city": "Os')]}
    _, response = await _exchange(client_scope_client, serve, _reply(message, finish))
    body = response.json()
    assert (body["status"], body["incomplete_details"]) == ("incomplete", {"reason": reason})
    assert body["output"][1]["status"] == "incomplete"


# --- errors -------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("body, param", [
    ({"previous_response_id": "resp_1"}, "previous_response_id"),
    ({"conversation": "conv_1"}, "conversation"),
    ({"background": True}, "background"),
    ({"prompt": {"id": "pmpt_1"}}, "prompt"),
    ({"tools": [TOOL, {"type": "web_search"}]}, "tools[1].type"),
    ({"tool_choice": {"type": "file_search"}}, "tool_choice"),
    ({"text": {"format": {"type": "grammar"}}}, "text.format"),
    ({"model": "m" * 201}, "model"),
    ({"input": None}, "input"),
    ({"input": []}, "input"),
    ({"input": [{"id": "msg_1"}]}, "input[0].type"),
    ({"input": [{"type": "web_search_call"}]}, "input[0].type"),
    ({"input": [{"role": "user", "content": [{"type": "input_file"}]}]}, "input[0].content[0].type"),
    ({"input": [{"type": "function_call_output", "output": "x"}]}, "input[0].call_id"),
])
async def test_unusable_requests_are_refused(client_scope_client, serve, body, param):  # noqa: F811
    sent, response = await _exchange(client_scope_client, serve, **body)
    assert sent is None
    _assert_error(response, 400, param)


@pytest.mark.asyncio
async def test_errors_of_providers_and_adapters(client_scope_client, serve):  # noqa: F811
    _, response = await _exchange(client_scope_client, serve, httpx.Response(
        400, json={"error": {"message": "bad schema, key sk-secret0"}}))
    message = _assert_error(response, 400)
    assert "bad schema" in message and "secret0" not in message
    # Named as the caller knows it.
    sent, response = await _exchange(client_scope_client, serve, provider="anthropic",
                                     text={"format": {"type": "json_object"}})
    assert sent is None
    _assert_error(response, 400, "text.format")


@pytest.mark.asyncio
async def test_authentication_and_steering(client_scope_client, raw_client, serve):  # noqa: F811
    _assert_error(await raw_client.post("/v1/responses", json={}), 401)
    app.dependency_overrides[require_client] = lambda: Caller(
        id="x", name="x", allowed_models=("*",))
    try:
        sent, response = await _exchange(client_scope_client, serve, service_tier="priority")
    finally:
        app.dependency_overrides.clear()
    assert sent is None
    _assert_error(response, 400, "service_tier")


# --- streaming ----------------------------------------------------------------

async def _stream(client, serve, *chunks, **body):  # noqa: F811
    upstream = Upstream(*chunks)
    sent, response = await _exchange(client, serve, upstream, stream=True, **body)
    assert response.headers["content-type"].startswith("text/event-stream")
    assert sent["stream_options"] == {"include_usage": True}
    events = []
    for event in response.text.strip().split("\n\n"):
        kind, data = event.split("\n")
        events.append(json.loads(data.removeprefix("data: ")))
        assert kind == f"event: {events[-1]['type']}"
    assert [e["sequence_number"] for e in events] == list(range(len(events)))
    assert upstream.closed
    return events


def _assemble(events):
    """Build the output from the deltas alone, checking the protocol on the way."""
    items, done = [], {}
    for event in events:
        kind, index = event["type"], event.get("output_index")
        if kind == "response.output_item.added":
            assert index == len(items) and event["item"]["status"] == "in_progress"
            items.append({**event["item"], "built": ""})
        elif kind.endswith(".delta"):
            assert event["item_id"] == items[index]["id"] and index not in done
            items[index]["built"] += event["delta"]
        elif kind == "response.output_item.done":
            item = done[index] = event["item"]
            final = item["content"][0]["text"] if item["type"] == "message" else item["arguments"]
            assert (item["id"], final) == (items[index]["id"], items[index]["built"])
    assert events[-1]["response"]["output"] == [done[i] for i in range(len(items))]
    return [i["built"] if i["type"] == "message" else (i["call_id"], i["name"], i["built"])
            for i in items]


@pytest.mark.asyncio
@pytest.mark.parametrize("finish, status", [("stop", "completed"), ("length", "incomplete")])
async def test_text_stream_is_the_exact_event_sequence(client_scope_client, serve, finish, status):  # noqa: F811
    events = await _stream(
        client_scope_client, serve, _chunk({"role": "assistant", "content": ""}),
        _chunk({"content": "Hel"}), _chunk({"content": "lo"}), _chunk(finish=finish),
        {**_chunk(), "choices": [], "usage": USAGE})
    assert [e["type"].removeprefix("response.") for e in events] == [
        "created", "in_progress", "output_item.added", "content_part.added", "output_text.delta",
        "output_text.delta", "output_text.done", "content_part.done", "output_item.done", status]
    assert events[0]["response"]["output"] == events[2]["item"]["content"] == []
    assert _assemble(events) == ["Hello"]
    final = events[-1]["response"]
    assert (final["status"], final["output"][0]["status"]) == (status, status)
    assert final["usage"]["total_tokens"] == 8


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
async def test_parallel_tool_calls_become_separate_items(client_scope_client, serve, chunks):  # noqa: F811
    events = await _stream(client_scope_client, serve, _chunk({"content": "Hi"}), *chunks)
    assert _assemble(events) == ["Hi", ("a", "fn_a", '{"x":1}'), ("b", "fn_b", '{"y":2}'), "bye"]
    assert events[-1]["type"] == "response.completed"


@pytest.mark.asyncio
async def test_a_call_cut_off_by_the_limit_is_never_done(client_scope_client, serve):  # noqa: F811
    events = await _stream(client_scope_client, serve, _tools(_part(0, '{"x":', "a"), finish="length"))
    assert "response.function_call_arguments.done" not in [e["type"] for e in events]
    assert events[-1]["type"] == "response.incomplete"
    assert events[-1]["response"]["output"][0]["status"] == "incomplete"


@pytest.mark.asyncio
@pytest.mark.parametrize("end", [[httpx.ReadError("reset sk-secret0")], []], ids=["reset", "no_finish"])
async def test_failure_mid_stream_is_a_failed_response(client_scope_client, serve, end):  # noqa: F811
    events = await _stream(client_scope_client, serve, _chunk({"content": "Hel"}), *end)
    assert [e["type"] for e in events][-2:] == ["response.output_text.delta", "response.failed"]
    response = events[-1]["response"]
    assert (response["status"], response["error"]["code"]) == ("failed", "server_error")
    assert response["output"][0]["status"] == "incomplete"
    assert "secret0" not in json.dumps(events)
