"""
POST /v1/messages when Anthropic is the target, or one of an alias's targets: the caller's own
request must reach Anthropic and Anthropic's own answer the caller, with the gateway's
guarantees intact. Only the network is mocked.
"""

import asyncio
import json

import httpx
import pytest

from core import pricing
from core.database import get_db
from core.key_manager import key_manager
from core.routes import save_route
from gateway import completions
from routing.breaker import breakers
from tests.conftest import TEST_CLIENT_TOKEN
from tests.test_streaming import STOP, USAGE, Upstream, _chunk, serve  # noqa: F401

pytestmark = pytest.mark.asyncio

CLAUDE = "claude-opus-5-6"
CACHED = {"cache_control": {"type": "ephemeral"}}
DOCUMENT = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "x"}}
THINKING = {"type": "thinking", "thinking": "", "signature": "EqQBCg+/=="}

# Everything here is lost or refused when it is translated to the OpenAI shape.
BODY = {
    "model": f"anthropic/{CLAUDE}", "max_tokens": 100, "top_k": 5, "field_of_2027": {"a": [1.0, None]},
    "thinking": {"type": "adaptive", "display": "summarized"},
    "system": [{"type": "text", "text": "Be brief\u2028", **CACHED}],
    "tools": [{"name": "t", "strict": True, "input_schema": {"type": "object"}, **CACHED},
              {"type": "web_search_20260318", "name": "web_search"}],
    "messages": [
        {"role": "user", "content": [DOCUMENT, {"type": "text", "text": "hi", **CACHED}]},
        {"role": "assistant", "content": [
            THINKING, {"type": "tool_use", "id": "toolu_1", "name": "t", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1"}]},
    ],
}
PLAIN = {"model": BODY["model"], "max_tokens": 9, "messages": [{"role": "user", "content": "hi"}]}
SENT = {**BODY, "model": CLAUDE}

ANSWER = {
    "id": "msg_1", "type": "message", "role": "assistant", "model": CLAUDE,
    "content": [THINKING, {"type": "text", "text": "h\u00e9", "citations": None}],
    "stop_reason": "end_turn", "stop_details": None,
    "usage": {"input_tokens": 100, "cache_creation_input_tokens": 300,
              "cache_read_input_tokens": 600, "output_tokens": 500, "service_tier": "standard"},
}
EVENTS = [
    {"type": "message_start", "message": {**ANSWER, "content": [], "stop_reason": None,
                                          "usage": {**ANSWER["usage"], "output_tokens": 1}}},
    {"type": "ping"},
    {"type": "content_block_start", "index": 0,
     "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
    {"type": "content_block_delta", "index": 0,
     "delta": {"type": "signature_delta", "signature": THINKING["signature"]}},
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
     "usage": {"output_tokens": 500}},
    {"type": "message_stop"},
]


def _error(status, kind, message="Its own words", **headers):
    return httpx.Response(status, headers=headers, json={
        "type": "error", "error": {"type": kind, "message": message}, "request_id": "req_1"})


def _openai_reply():
    return httpx.Response(200, json={
        "id": "c1", "model": "m-1", "usage": USAGE,
        "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}]})


async def _last_row():
    cursor = await (await get_db()).execute("SELECT * FROM request_log ORDER BY id DESC LIMIT 1")
    return dict(await cursor.fetchone())


def _parse(response):
    assert response.headers["content-type"].startswith("text/event-stream")
    events = []
    for block in response.text.strip().split("\n\n"):
        kind, data = block.split("\n")
        events.append(json.loads(data.removeprefix("data: ")))
        assert kind == f"event: {events[-1]['type']}"
    return events


async def _alias(*targets):
    await save_route("mix", "priority", [
        {"provider": provider, "model": model, "weight": 1} for provider, model in targets])


@pytest.fixture
def post(client_scope_client):
    async def _post(body=BODY, path="/v1/messages", headers=None, **extra):
        return await client_scope_client.post(path, json={**body, **extra}, headers=headers)
    return _post


# --- what goes in and what comes out --------------------------------------------

async def test_request_and_response_are_untouched(post, serve):  # noqa: F811
    await key_manager.add_key("anthropic", "sk-ant-1")
    upstream = httpx.Response(200, json=ANSWER)
    requests = serve(upstream)
    response = await post()

    assert str(requests[0].url) == "https://api.anthropic.com/v1/messages"
    assert json.loads(requests[0].content) == SENT
    assert response.status_code == 200
    assert response.content == upstream.content  # byte for byte
    assert response.headers["content-type"] == "application/json"
    assert (response.headers["X-Provider"], response.headers["X-Cache"]) == ("anthropic", "BYPASS")
    assert response.headers["request-id"] == response.headers["X-Request-ID"]


async def test_usage_and_cost(post, serve):  # noqa: F811
    await key_manager.add_key("anthropic", "k")
    await pricing.set_price("anthropic", CLAUDE, 4, 20, 0.2, 5)
    for reply, stream in ((httpx.Response(200, json=ANSWER), False),
                          (Upstream(*EVENTS, done=False), True)):
        serve(reply)
        await post(stream=stream)
        row = await _last_row()
        assert (row["prompt_tokens"], row["cached_tokens"], row["cache_write_tokens"],
                row["completion_tokens"]) == (1000, 600, 300, 500)
        # 100 * 4 + 600 * 0.2 + 300 * 5 + 500 * 20 = 12020 millionths
        assert row["cost_usd"] == pytest.approx(0.01202)
        assert (row["status"], row["model"], row["provider_model"], row["stream"]) == (
            "success", BODY["model"], CLAUDE, stream)


async def test_only_two_headers_are_forwarded(raw_client, serve):  # noqa: F811
    await key_manager.add_key("anthropic", "gateway-key")
    requests = serve(httpx.Response(200, json=ANSWER), httpx.Response(200, json=ANSWER))
    response = await raw_client.post("/v1/messages", json=PLAIN, headers=[
        ("x-api-key", TEST_CLIENT_TOKEN), ("anthropic-version", "2026-10-21"),
        ("anthropic-beta", "a-1,b-2"), ("anthropic-beta", "c-3"),
        ("cookie", "session=1"), ("x-secret", "1"), ("user-agent", "caller")])
    assert response.status_code == 200
    sent = requests[0].headers
    assert (sent["x-api-key"], sent["anthropic-version"], sent["anthropic-beta"]) == (
        "gateway-key", "2026-10-21", "a-1,b-2,c-3")
    assert not {"cookie", "x-secret", "authorization"} & set(sent)
    assert sent["user-agent"] != "caller"
    assert TEST_CLIENT_TOKEN not in str(sent)

    await raw_client.post("/v1/messages", json=PLAIN, headers={"x-api-key": TEST_CLIENT_TOKEN})
    assert requests[1].headers["anthropic-version"] == "2023-06-01"
    assert "anthropic-beta" not in requests[1].headers


async def test_cache_warming_request(post, serve):  # noqa: F811
    """max_tokens 0 is how Anthropic's prompt cache is filled. Others cannot do that."""
    await key_manager.add_key("anthropic", "k")
    await key_manager.add_key("groq", "k")
    requests = serve(httpx.Response(200, json=ANSWER))
    assert (await post(PLAIN, max_tokens=0)).status_code == 200
    assert (await post(PLAIN, max_tokens=0, model="groq/m")).status_code == 400
    assert len(requests) == 1


# --- streams --------------------------------------------------------------------

async def test_events_are_passed_through(post, serve):  # noqa: F811
    await key_manager.add_key("anthropic", "k")
    requests = serve(Upstream(*EVENTS, done=False))
    response = await post(stream=True)
    assert _parse(response) == EVENTS
    assert json.loads(requests[0].content) == {**SENT, "stream": True}
    assert response.headers["X-Cache"] == "BYPASS"


@pytest.mark.parametrize("tail, error", [
    ([], "api_error"),  # it just stops, even though the stop_reason was sent
    ([httpx.ReadError("reset")], "api_error"),
    ([{"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}],
     "overloaded_error"),
])
async def test_a_cut_stream_never_looks_complete(post, serve, tail, error):  # noqa: F811
    await key_manager.add_key("anthropic", "k")
    upstream = Upstream(*EVENTS[:-1], *tail, done=False)
    serve(upstream)
    *events, last = _parse(await post(stream=True))
    assert events == EVENTS[:-1]
    assert (last["type"], last["error"]["type"]) == ("error", error)
    if error != "api_error":
        assert last["error"]["message"] == "Overloaded"
    assert upstream.closed
    row = await _last_row()
    assert (row["status"], row["prompt_tokens"]) == ("error", 1000)


async def test_upstream_is_closed_when_the_client_leaves(clean_db, serve):  # noqa: F811
    from gateway.main import app

    await key_manager.add_key("anthropic", "k")
    upstream = Upstream(*EVENTS[:3], hang=True)
    serve(upstream)
    body = json.dumps({**PLAIN, "stream": True}).encode()
    first_event = asyncio.Event()
    incoming = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if incoming:
            return incoming.pop()
        await first_event.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message.get("body"):
            first_event.set()

    await asyncio.wait_for(app({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": "/v1/messages", "raw_path": b"/v1/messages",
        "query_string": b"", "server": ("test", 80), "client": ("test", 1), "headers": [
            (b"content-type", b"application/json"), (b"x-api-key", TEST_CLIENT_TOKEN.encode())],
    }, receive, send), 5)
    assert upstream.closed
    row = await _last_row()
    assert (row["status"], row["prompt_tokens"]) == ("cancelled", 1000)


# --- failures -------------------------------------------------------------------

@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", [
    _error(429, "rate_limit_error", **{"retry-after": "30"}), _error(401, "authentication_error"),
    _error(529, "overloaded_error")], ids=["429", "401", "529"])
async def test_next_key_answers(post, serve, failure, stream):  # noqa: F811
    first = await key_manager.add_key("anthropic", "k1")
    await key_manager.add_key("anthropic", "k2")
    good = Upstream(*EVENTS, done=False) if stream else httpx.Response(200, json=ANSWER)
    requests = serve(failure, good)
    response = await post(stream=stream)
    assert (_parse(response) == EVENTS) if stream else (response.json() == ANSWER)
    assert [r.headers["x-api-key"] for r in requests] == ["k1", "k2"]
    assert [json.loads(r.content) for r in requests] == [{**SENT, "stream": stream}] * 2
    key = next(k for k in await key_manager.list_keys() if k["id"] == first)
    assert bool(key["is_enabled"]) == (failure.status_code != 401)
    assert (await _last_row())["attempts"] == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("upstream, status, kind", [
    (_error(400, "invalid_request_error"), 400, "invalid_request_error"),
    (_error(400, "billing_error"), 400, "billing_error"),  # not what the status would suggest
    (_error(429, "rate_limit_error", **{"retry-after": "30"}), 429, "rate_limit_error"),
    (_error(529, "overloaded_error"), 502, "overloaded_error"),
])
async def test_errors_keep_their_type_and_message(post, serve, upstream, status, kind, stream):  # noqa: F811
    await key_manager.add_key("anthropic", "k")
    serve(upstream)
    response = await post(stream=stream)
    body = response.json()
    assert (response.status_code, body["type"]) == (status, "error")
    assert body["error"] == {"type": kind, "message": "Its own words"}
    assert body["request_id"] == response.headers["request-id"]
    assert response.headers.get("retry-after") == ("30" if status == 429 else None)


async def test_an_error_as_the_first_event(post, serve):  # noqa: F811
    await key_manager.add_key("anthropic", "k")
    serve(Upstream({"type": "error", "error": {"type": "overloaded_error", "message": "Busy"}}))
    response = await post(stream=True)
    assert response.status_code == 502
    assert response.json()["error"] == {"type": "overloaded_error", "message": "Busy"}


async def test_a_bad_gateway_key_is_not_blamed_on_the_caller(post, serve):  # noqa: F811
    await key_manager.add_key("anthropic", "k")
    serve(_error(401, "authentication_error"))
    response = await post()
    assert (response.status_code, response.json()["error"]["type"]) == (502, "api_error")


# --- aliases that mix providers ---------------------------------------------------

@pytest.mark.parametrize("stream", [False, True])
async def test_fallback_from_anthropic(post, serve, stream):  # noqa: F811
    await key_manager.add_key("anthropic", "k")
    await key_manager.add_key("groq", "k")
    await _alias(("anthropic", CLAUDE), ("groq", "m"))
    chunks = Upstream(_chunk({"content": "hello"}), STOP)
    requests = serve(_error(503, "api_error"), chunks if stream else _openai_reply())
    response = await post(PLAIN, model="mix", stream=stream, thinking={"type": "adaptive"})

    native, translated = (json.loads(r.content) for r in requests)
    assert (native["model"], native["thinking"]) == (CLAUDE, {"type": "adaptive"})
    assert translated["model"] == "m" and "thinking" not in translated
    assert response.headers["X-Provider"] == "groq"
    if stream:
        events = _parse(response)
        assert events[-1] == {"type": "message_stop"}
        assert events[2]["delta"] == {"type": "text_delta", "text": "hello"}
    else:
        assert response.json()["content"] == [{"type": "text", "text": "hello"}]
    assert breakers["anthropic"].failures == 1  # classified like any other outage


@pytest.mark.parametrize("stream", [False, True])
async def test_fallback_to_anthropic(post, serve, stream):  # noqa: F811
    await key_manager.add_key("anthropic", "k")
    await key_manager.add_key("groq", "k")
    await _alias(("groq", "m"), ("anthropic", CLAUDE))
    good = Upstream(*EVENTS, done=False) if stream else httpx.Response(200, json=ANSWER)
    requests = serve(httpx.Response(503), good)
    response = await post(PLAIN, model="mix", stream=stream)
    assert json.loads(requests[1].content) == {**PLAIN, "model": CLAUDE, "stream": stream}
    assert (_parse(response) == EVENTS) if stream else (response.json() == ANSWER)


async def test_what_only_anthropic_takes_skips_the_others(post, serve):  # noqa: F811
    await key_manager.add_key("anthropic", "k")
    await key_manager.add_key("groq", "k")
    await _alias(("groq", "m"), ("anthropic", CLAUDE))
    requests = serve(httpx.Response(200, json=ANSWER))
    response = await post(model="mix")
    assert response.json() == ANSWER
    assert [r.url.host for r in requests] == ["api.anthropic.com"]
    assert (await _last_row())["attempts"] == 1

    # No target can take it.
    await _alias(("groq", "m"), ("google", "g"))
    await key_manager.add_key("google", "k")
    response = await post(model="mix")
    assert response.status_code == 400 and len(requests) == 1
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert "document" in response.json()["error"]["message"]
    assert (await _last_row())["status"] == "rejected"


async def test_ids_from_other_providers_are_valid_for_anthropic(post, serve):  # noqa: F811
    """Gemini's signature travels in the tool_use id, and Anthropic allows only [a-zA-Z0-9_-]."""
    await key_manager.add_key("google", "k")
    call = {"id": "a", "type": "function", "extra_content": {"google": {"thought_signature": "x"}},
            "function": {"name": "t", "arguments": "{}"}}
    serve(httpx.Response(200, json={"id": "c", "model": "g", "usage": USAGE, "choices": [
        {"message": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}))
    [block] = (await post(PLAIN, model="google/g")).json()["content"]
    assert block["id"].replace("_", "").replace("-", "").isalnum()


@pytest.mark.parametrize("targets, cached", [
    ([("groq", "m")], True), ([("groq", "m"), ("anthropic", CLAUDE)], False)])
async def test_only_translated_requests_use_the_cache(post, serve, monkeypatch, targets, cached):  # noqa: F811
    await key_manager.add_key("groq", "k")
    await _alias(*targets)
    looked_up = []

    async def lookup(slot):
        looked_up.append(slot)
    monkeypatch.setattr(completions.cache, "get_cached_response", lookup)
    serve(_openai_reply())
    response = await post(PLAIN, model="mix")
    assert response.headers["X-Cache"] == ("MISS" if cached else "BYPASS")
    assert len(looked_up) == cached


# --- count_tokens -----------------------------------------------------------------

COUNT = "/v1/messages/count_tokens"


async def test_anthropic_counts_its_own_tokens(post, serve):  # noqa: F811
    first = await key_manager.add_key("anthropic", "k1")
    await key_manager.add_key("anthropic", "k2")
    requests = serve(_error(429, "rate_limit_error"), httpx.Response(200, json={"input_tokens": 77}))
    response = await post(path=COUNT, headers={"anthropic-beta": "a-1"})
    assert response.json() == {"input_tokens": 77}
    assert [r.headers["x-api-key"] for r in requests] == ["k1", "k2"]
    assert str(requests[1].url) == "https://api.anthropic.com/v1/messages/count_tokens"
    assert requests[1].headers["anthropic-beta"] == "a-1"
    assert json.loads(requests[1].content) == SENT
    # Counting has a rate limit of its own, so the first key can still answer messages.
    key = next(k for k in await key_manager.list_keys() if k["id"] == first)
    assert key["rate_limit_remaining_requests"] != 0


@pytest.mark.parametrize("failure", [
    None, _error(400, "invalid_request_error"), _error(500, "api_error"), httpx.Response(200, text="?")])
async def test_counting_falls_back_to_an_estimate(post, serve, failure):  # noqa: F811
    if failure:
        await key_manager.add_key("anthropic", "k")
    serve(failure)
    response = await post(path=COUNT)
    assert response.status_code == 200 and response.json()["input_tokens"] > 10
    assert breakers["anthropic"].failures == 0


async def test_other_models_are_estimated_locally(post, serve):  # noqa: F811
    await key_manager.add_key("anthropic", "k")
    await _alias(("groq", "m"), ("anthropic", CLAUDE))
    requests = serve()
    for model in ("groq/m", "mix"):
        assert (await post(path=COUNT, model=model)).json()["input_tokens"] > 10
    assert requests == []
