"""
`stream: true`, end to end with only the network mocked.

The promise under test: a client can always tell a finished answer from one that was cut
off. A finished stream ends with [DONE]. Anything else ends with an `error` event and no
[DONE], or with a plain HTTP error if nothing had been sent yet.
"""

import asyncio
import json

import httpx
import pytest
from unittest.mock import AsyncMock

from core.database import get_usage_stats
from core.key_manager import key_manager
from core.metrics import PROVIDER_REQUESTS, TOKENS_PROCESSED
from gateway import main as gateway_main
from tests.conftest import TEST_CLIENT_TOKEN

BODY = {"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]}


class Upstream(httpx.AsyncByteStream):
    """A provider's SSE body. An exception among the events is raised; `hang` never ends."""

    def __init__(self, *events, done=True, hang=False):
        self.events, self.done, self.hang, self.closed = events, done, hang, False

    async def __aiter__(self):
        for event in self.events:
            if isinstance(event, Exception):
                raise event
            raw = f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode()
            # Split mid-event, as a network would.
            yield raw[:9]
            yield raw[9:]
        if self.hang:
            await asyncio.Event().wait()
        if self.done:
            yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.closed = True


def _chunk(delta=None, finish=None, **extra):
    return {
        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m",
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}], **extra,
    }


USAGE = {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
HELLO = _chunk({"role": "assistant", "content": "Hel\u2028lo"})  # U+2028 is legal in JSON
STOP = _chunk(finish="stop")
USAGE_CHUNK = {**_chunk(), "choices": [], "usage": USAGE}

ANTHROPIC_START = {"type": "message_start", "message": {
    "id": "msg_1", "model": "claude-x", "usage": {"input_tokens": 25, "output_tokens": 1}}}


@pytest.fixture
def serve(mock_upstream):
    """Answer the provider calls with `replies`, in order. Returns the requests received."""
    def _serve(*replies):
        requests, queue = [], list(replies)

        def handler(request):
            requests.append(request)
            reply = queue.pop(0)
            return httpx.Response(200, stream=reply) if isinstance(reply, Upstream) else reply

        mock_upstream(handler)
        return requests
    return _serve


async def _post(client, **extra):
    """Returns (response, list of SSE payloads, with [DONE] left as a string)."""
    resp = await client.post("/v1/chat/completions", json={**BODY, **extra})
    lines = [line for line in resp.text.split("\n") if line]
    if resp.status_code != 200:
        return resp, None
    assert all(line.startswith("data: ") for line in lines)
    return resp, [e if e == "[DONE]" else json.loads(e) for e in (x[6:] for x in lines)]


def _count(metric, key_id, **labels):
    return metric.labels(key_label=str(key_id), **labels)._value.get()


# --- a stream that finishes ---------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["groq", "google"])
async def test_chunks_are_relayed(client_scope_client, serve, provider):
    key_id = await key_manager.add_key(provider, "k")
    requests = serve(Upstream(HELLO, STOP, USAGE_CHUNK))

    resp, events = await _post(client_scope_client, provider=provider)

    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["X-Provider"] == provider
    # The caller did not ask for usage, so it gets no chunk with empty `choices`.
    assert events == [HELLO, STOP, "[DONE]"]
    sent = json.loads(requests[0].content)
    assert sent["stream"] is True
    assert sent["stream_options"] == {"include_usage": True}

    # Usage is accounted for all the same.
    assert _count(PROVIDER_REQUESTS, key_id, provider=provider, status="success") == 1
    assert _count(TOKENS_PROCESSED, key_id, provider=provider, direction="input") == 5
    stats = {row["key_id"]: row for row in await get_usage_stats(5)}
    assert stats[key_id]["request_count"] == 1
    assert stats[key_id]["total_tokens"] == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("upstream", [
    Upstream(HELLO, STOP, USAGE_CHUNK),
    Upstream({**HELLO, "usage": {"prompt_tokens": 5}}, {**STOP, "usage": USAGE}),
    Upstream(HELLO, {**STOP, "x_groq": {"usage": USAGE}}),
], ids=["own_chunk", "on_every_chunk", "x_groq"])
async def test_usage_is_one_final_chunk_when_requested(client_scope_client, serve, upstream):
    await key_manager.add_key("groq", "k")
    serve(upstream)
    _, events = await _post(client_scope_client, stream_options={"include_usage": True})

    assert events[-1] == "[DONE]"
    assert (events[-2]["choices"], events[-2]["usage"]) == ([], USAGE)
    assert all("usage" not in e for e in events[:-2])


@pytest.mark.asyncio
async def test_anthropic_stream_is_translated(client_scope_client, serve):
    def block(index, start, *deltas):
        yield {"type": "content_block_start", "index": index, "content_block": start}
        for delta in deltas:
            yield {"type": "content_block_delta", "index": index, "delta": delta}
        yield {"type": "content_block_stop", "index": index}

    def tool(index, id, *json_parts):
        return block(index, {"type": "tool_use", "id": id, "name": f"fn_{id}", "input": {}},
                     *({"type": "input_json_delta", "partial_json": p} for p in json_parts))

    await key_manager.add_key("anthropic", "k")
    requests = serve(Upstream(
        ANTHROPIC_START,
        *block(0, {"type": "thinking", "thinking": ""},
               {"type": "signature_delta", "signature": "s"}),
        {"type": "ping"},
        *block(1, {"type": "text", "text": ""}, {"type": "text_delta", "text": "Checking"}),
        *tool(2, "a", "", '{"city":', '"Oslo"}'),
        *tool(3, "b", ""),  # no arguments
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
         "usage": {"input_tokens": None, "output_tokens": 15}},
        {"type": "message_stop"},
        done=False,
    ))

    _, events = await _post(
        client_scope_client, provider="anthropic", stream_options={"include_usage": True}
    )

    sent = json.loads(requests[0].content)
    assert sent["stream"] is True and "stream_options" not in sent
    assert events.pop() == "[DONE]"
    assert events.pop()["usage"] == {
        "prompt_tokens": 25, "completion_tokens": 15, "total_tokens": 40}
    assert all(e["object"] == "chat.completion.chunk" and e["id"] == "msg_1" for e in events)

    choices = [e["choices"][0] for e in events]
    assert [c["finish_reason"] for c in choices] == [None] * (len(choices) - 1) + ["tool_calls"]
    assert "".join(c["delta"].get("content", "") for c in choices) == "Checking"

    # Assemble the calls as an OpenAI client does: by index, joining the arguments.
    calls = {}
    for c in choices:
        for part in c["delta"].get("tool_calls", []):
            call = calls.setdefault(part["index"], {"arguments": ""})
            call["id"] = part.get("id", call.get("id"))
            call["arguments"] += part["function"]["arguments"]
    assert calls == {
        0: {"id": "a", "arguments": '{"city":"Oslo"}'},
        1: {"id": "b", "arguments": "{}"},
    }


@pytest.mark.asyncio
async def test_stream_is_served_when_the_cache_breaks(client_scope_client, serve, monkeypatch):
    broken = AsyncMock(side_effect=RuntimeError("cache bug"))
    monkeypatch.setattr(gateway_main.cache, "get_cached_response", broken)
    monkeypatch.setattr(gateway_main.cache, "set_cached_response", broken)
    await key_manager.add_key("groq", "k")
    serve(Upstream(HELLO, STOP))
    resp, events = await _post(client_scope_client)
    assert events == [HELLO, STOP, "[DONE]"]
    assert resp.headers["X-Cache"] == "BYPASS"
    assert broken.await_count == 2  # looked up, and stored once finished


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["ends", "stays_open", "breaks"])
async def test_what_follows_done_does_not_matter(client_scope_client, serve, ending):
    """The body is read to its end so the connection can be reused, but not at any price."""
    class AfterDone(Upstream):
        read_to_end = False

        async def __aiter__(self):
            async for raw in super().__aiter__():
                yield raw
            if ending == "stays_open":
                await asyncio.Event().wait()
            if ending == "breaks":
                raise httpx.ReadError("reset")
            self.read_to_end = True

    await key_manager.add_key("groq", "k")
    upstream = AfterDone(HELLO, STOP)
    serve(upstream)
    _, events = await asyncio.wait_for(_post(client_scope_client), timeout=5)
    assert events == [HELLO, STOP, "[DONE]"]
    assert upstream.closed
    assert upstream.read_to_end == (ending == "ends")


# --- failures before the first chunk ------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    httpx.Response(503),
    Upstream({"error": {"message": "overloaded"}}),
    Upstream(httpx.ReadError("reset")),
    Upstream(),
], ids=["http_503", "error_event", "connection_reset", "empty_stream"])
async def test_fails_over_before_the_first_chunk(client_scope_client, serve, failure):
    await key_manager.add_key("groq", "key-a")
    await key_manager.add_key("groq", "key-b")
    requests = serve(failure, Upstream(HELLO, STOP))

    _, events = await _post(client_scope_client)

    assert events == [HELLO, STOP, "[DONE]"]
    assert len({r.headers["Authorization"] for r in requests}) == 2


@pytest.mark.asyncio
async def test_failure_on_every_key_is_an_http_error(client_scope_client, serve):
    await key_manager.add_key("groq", "k")
    serve(httpx.Response(503))
    resp, _ = await _post(client_scope_client)
    assert resp.status_code == 502


@pytest.mark.asyncio
async def test_rejected_request_keeps_the_provider_message(client_scope_client, serve):
    await key_manager.add_key("groq", "key-a")
    await key_manager.add_key("groq", "key-b")
    requests = serve(httpx.Response(400, json={"error": {"message": "bad tool schema"}}))
    resp, _ = await _post(client_scope_client)
    assert resp.status_code == 400
    assert resp.json()["error"]["message"] == "bad tool schema"
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_unauthenticated_stream_is_refused(raw_client, serve):
    requests = serve()
    resp, _ = await _post(raw_client)
    assert resp.status_code == 401
    assert requests == []


# --- failures after the first chunk -------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("provider, upstream", [
    ("groq", Upstream(HELLO, done=False)),
    ("groq", Upstream(HELLO, done=True)),
    ("groq", Upstream(HELLO, httpx.ReadError("reset"))),
    ("groq", Upstream(HELLO, {"error": {"message": "overloaded"}})),
    ("groq", Upstream(HELLO, {**_chunk(), "x_groq": {"error": "overloaded"}})),
    ("anthropic", Upstream(ANTHROPIC_START, done=False)),
    ("anthropic", Upstream(ANTHROPIC_START, {"type": "error", "error": {"type": "overloaded_error"}})),
], ids=["truncated", "done_without_finish", "connection_reset", "error_event", "x_groq_error",
        "anthropic_truncated", "anthropic_error"])
async def test_interrupted_stream_ends_with_an_error(
    client_scope_client, serve, provider, upstream
):
    """The client already holds part of an answer: no other key, no [DONE], an error."""
    key_ids = [await key_manager.add_key(provider, k) for k in ("key-a", "key-b")]
    requests = serve(upstream)

    resp, events = await _post(client_scope_client, provider=provider)

    assert resp.status_code == 200  # already sent when the stream broke
    assert "[DONE]" not in events
    assert events[-1]["error"]["type"] == "upstream_error"
    assert len(events) == 2
    assert len(requests) == 1
    assert upstream.closed
    assert sum(_count(PROVIDER_REQUESTS, k, provider=provider, status="error") for k in key_ids) == 1


# --- client disconnects -------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("events", [[ANTHROPIC_START], []], ids=["mid_stream", "before_first_chunk"])
async def test_client_disconnect_closes_the_upstream_request(clean_db, serve, events):
    """
    Drives the app as a server would, because httpx's ASGITransport cannot hang up. The
    upstream never ends by itself, so without the close this would time out.
    """
    key_id = await key_manager.add_key("anthropic", "k")
    upstream = Upstream(*events, hang=True)
    serve(upstream)
    hang_up = asyncio.Event()
    body = [{"type": "http.request", "body": json.dumps({**BODY, "provider": "anthropic"}).encode()}]

    async def receive():
        if body:
            return body.pop()
        if events:
            await hang_up.wait()
        else:
            await asyncio.sleep(0.05)
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body":
            hang_up.set()

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},  # as uvicorn sends
        "http_version": "1.1", "method": "POST", "scheme": "http", "query_string": b"",
        "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions",
        "headers": [(b"content-type", b"application/json"),
                    (b"authorization", f"Bearer {TEST_CLIENT_TOKEN}".encode())],
    }
    await asyncio.wait_for(gateway_main.app(scope, receive, send), timeout=5)

    assert upstream.closed
    assert _count(PROVIDER_REQUESTS, key_id, provider="anthropic", status="cancelled") == 1
    stats = {row["key_id"]: row for row in await get_usage_stats(5)}
    assert stats[key_id]["request_count"] == 1
    assert stats[key_id]["total_tokens"] == (26 if events else 0)  # what was known by then
