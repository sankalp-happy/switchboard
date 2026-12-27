"""
The response cache over HTTP and against a real redis-server, which is started on a private
port (skipped if the binary is missing). Only the provider and the embedding call are faked.
"""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import time
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
import pytest_asyncio
import redis as sync_redis
import redis.asyncio as redis

from cache import redis_client as cache_module
from cache.redis_client import ENTRY, INDEX, RedisCache
from core import request_log
from core.key_manager import key_manager
from core.metrics import CACHE_HITS, CACHE_MISSES
from gateway import main as gateway_main
from tests.conftest import TEST_CLIENT_TOKEN, TEST_CLIENT_TOKEN_2
from tests.test_semantic_cache import _lookup, _request, _response, _store
from tests.test_streaming import HELLO, STOP, USAGE, USAGE_CHUNK, Upstream, _chunk

URL = "/v1/chat/completions"
BODY = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
STREAM = {**BODY, "stream": True, "stream_options": {"include_usage": True}}
TEXT = "Hel\u2028lo"


@pytest.fixture(scope="module")
def redis_url(tmp_path_factory):
    binary = shutil.which("redis-server") or "/opt/homebrew/bin/redis-server"
    if not os.path.exists(binary):
        pytest.skip("redis-server is not installed")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen(
        [binary, "--port", str(port), "--bind", "127.0.0.1", "--save", "", "--dir",
         str(tmp_path_factory.mktemp("redis"))], stdout=subprocess.DEVNULL)
    client = sync_redis.Redis(port=port)
    for _ in range(100):
        try:
            client.ping()
            break
        except sync_redis.ConnectionError:
            time.sleep(0.05)
    yield f"redis://127.0.0.1:{port}/0"
    server.terminate()
    server.wait()


@pytest_asyncio.fixture
async def cache(redis_url, monkeypatch):
    """The gateway's own cache, on an empty real Redis, without embeddings."""
    client = redis.from_url(redis_url)
    await client.flushall()
    monkeypatch.setattr(gateway_main.cache, "redis_client", client)
    monkeypatch.setattr(gateway_main.cache, "_redis_down_until", 0)
    yield gateway_main.cache
    await client.aclose()


@pytest_asyncio.fixture
async def upstream(clean_db, mock_upstream):
    """Answers chat requests, streamed or not. `.stream` replaces the streamed events."""
    class State:
        calls = 0
        stream = (HELLO, STOP, USAGE_CHUNK)

    def handler(request):
        State.calls += 1
        if json.loads(request.content).get("stream"):
            return httpx.Response(200, stream=Upstream(*State.stream))
        return httpx.Response(200, json={
            "id": "c1", "object": "chat.completion", "created": 1, "model": "m", "usage": USAGE,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": TEXT},
                         "finish_reason": "stop"}]})

    mock_upstream(handler)
    await key_manager.add_key("groq", "k")
    return State


@pytest.fixture
def records(monkeypatch):
    rows = []

    async def record(entry):
        rows.append(entry)

    monkeypatch.setattr(request_log, "record", record)
    return rows


def _events(resp):
    data = [line[6:] for line in resp.text.split("\n") if line]
    return [e if e == "[DONE]" else json.loads(e) for e in data]


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


# --- over HTTP ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_exact_hit_without_google(client_scope_client, cache, upstream, records):
    first = await client_scope_client.post(URL, json=BODY)
    second = await client_scope_client.post(URL, json=BODY)

    assert (first.headers["X-Cache"], second.headers["X-Cache"]) == ("MISS", "HIT")
    assert second.headers["X-Cache-Type"] == "exact"
    assert "X-Semantic-Similarity" not in second.headers
    assert second.json() == first.json()
    assert upstream.calls == 1
    # Enough to price what the hit saved.
    hit = records[1]
    assert (hit.cache, hit.provider, hit.provider_model, hit.attempts) == ("HIT", "groq", "m", 0)
    assert (hit.prompt_tokens, hit.completion_tokens) == (5, 3)


@pytest.mark.asyncio
async def test_callers_do_not_share_answers(raw_client, cache, upstream):
    async def x_cache(token):
        return (await raw_client.post(URL, json=BODY, headers=_bearer(token))).headers["X-Cache"]

    assert await x_cache(TEST_CLIENT_TOKEN) == "MISS"
    assert await x_cache(TEST_CLIENT_TOKEN_2) == "MISS"
    assert await x_cache(TEST_CLIENT_TOKEN) == "HIT"


@pytest.mark.asyncio
async def test_semantic_hit_reports_its_similarity(client_scope_client, cache, upstream, monkeypatch):
    monkeypatch.setattr(cache, "_get_embedding", AsyncMock(return_value=np.array([1.0, 0.0])))
    await client_scope_client.post(URL, json=BODY)
    resp = await client_scope_client.post(
        URL, json={**BODY, "messages": [{"role": "user", "content": "hello"}]})
    assert resp.headers["X-Cache-Type"] == "semantic"
    assert resp.headers["X-Semantic-Similarity"] == "1.0000"


@pytest.mark.asyncio
async def test_stream_is_stored_and_replayed(client_scope_client, cache, upstream, records):
    live = await client_scope_client.post(URL, json=STREAM)
    replayed = await client_scope_client.post(URL, json=STREAM)
    plain = await client_scope_client.post(URL, json=BODY)

    assert _events(live) == [HELLO, STOP, USAGE_CHUNK, "[DONE]"]  # untouched by the cache
    assert upstream.calls == 1
    *chunks, usage, done = _events(replayed)
    assert done == "[DONE]"
    assert (usage["choices"], usage["usage"]) == ([], USAGE)
    assert all(c["object"] == "chat.completion.chunk" and c["id"] == "c1" for c in chunks)
    choices = [c["choices"][0] for c in chunks]
    assert choices[0]["delta"]["role"] == "assistant"
    assert "".join(c["delta"].get("content", "") for c in choices) == TEXT
    assert [c["finish_reason"] for c in choices] == [None] * (len(choices) - 1) + ["stop"]

    assert plain.headers["X-Cache"] == "HIT"
    assert plain.json()["choices"][0]["message"] == {"role": "assistant", "content": TEXT}
    assert plain.json()["usage"] == USAGE
    assert [(r.cache, r.status, r.stream) for r in records] == [
        ("MISS", "success", True), ("HIT", "success", True), ("HIT", "success", False)]


@pytest.mark.asyncio
async def test_replay_without_usage_from_a_plain_answer(client_scope_client, cache, upstream):
    await client_scope_client.post(URL, json=BODY)
    resp = await client_scope_client.post(URL, json={**BODY, "stream": True})
    assert resp.headers["X-Cache"] == "HIT"
    assert all(e == "[DONE]" or e["choices"] for e in _events(resp))


@pytest.mark.asyncio
@pytest.mark.parametrize("events", [
    (HELLO,),
    (HELLO, httpx.ReadError("reset")),
    (HELLO, _chunk(finish="length")),
    (_chunk({"tool_calls": [{"index": 0, "id": "a"}]}), STOP),
    (_chunk({"refusal": "No."}), STOP),
    (_chunk({"content": "x", "reasoning": "y"}), STOP),
    ({**HELLO, "choices": [{**HELLO["choices"][0], "logprobs": {"content": []}}]}, STOP),
    ({**HELLO, "citations": ["https://example.com"]}, STOP),
    (HELLO, STOP, {**USAGE_CHUNK, "usage": {**USAGE, "total_tokens": None}}),
], ids=["truncated", "reset", "length", "tool_calls", "refusal", "unknown_delta", "logprobs",
        "unknown_field", "odd_usage"])
async def test_stream_that_cannot_be_repeated_is_not_stored(
    client_scope_client, cache, upstream, events
):
    upstream.stream = events
    await client_scope_client.post(URL, json=STREAM)
    assert await cache.count() == 0


@pytest.mark.asyncio
async def test_cancelled_stream_is_not_stored_but_is_logged(cache, upstream, records):
    """The client leaves after the first chunk, of a live stream and of a replayed one."""
    from core.schemas import ChatCompletionRequest
    from gateway.auth import Caller
    from gateway.completions import complete
    from starlette.requests import Request

    async def receive():
        await asyncio.Event().wait()

    async def leave_early():
        http_request = Request({"type": "http", "headers": []}, receive)
        result = await complete(
            ChatCompletionRequest(**STREAM), Caller("c", "c"), http_request, URL)
        chunks = aiter(result.stream)
        await anext(chunks)
        await chunks.aclose()
        await result.stream.aclose()

    await leave_early()
    assert await cache.count() == 0
    await _store(cache, _request(), caller="c")
    await leave_early()
    assert [(r.cache, r.status) for r in records] == [("MISS", "cancelled"), ("HIT", "cancelled")]


@pytest.mark.asyncio
async def test_cache_control(client_scope_client, cache, upstream):
    async def x_cache(value=None, body=BODY):
        headers = {"Cache-Control": value} if value else {}
        return (await client_scope_client.post(URL, json=body, headers=headers)).headers["X-Cache"]

    before = CACHE_HITS._value.get(), CACHE_MISSES._value.get()
    assert await x_cache("no-store") == "BYPASS"
    assert await cache.count() == 0
    assert await x_cache("No-Cache") == "BYPASS"
    assert await x_cache("max-age=0, no-cache") == "BYPASS"
    assert upstream.calls == 3
    assert (CACHE_HITS._value.get(), CACHE_MISSES._value.get()) == before
    assert await x_cache() == "HIT"  # no-cache stored it
    tools = {**BODY, "tools": [{"type": "function", "function": {"name": "f"}}]}
    assert await x_cache(body=tools) == "BYPASS"


@pytest.mark.asyncio
async def test_ttl_zero_disables_the_cache(client_scope_client, cache, upstream, monkeypatch):
    monkeypatch.setattr(cache, "ttl", 0)
    for _ in range(2):
        resp = await client_scope_client.post(URL, json=BODY)
        assert resp.headers["X-Cache"] == "BYPASS"
    assert await cache.count() == 0


@pytest.mark.asyncio
async def test_admin_counts_and_clears_only_its_own_keys(admin_client, client_scope_client, cache,
                                                         monkeypatch):
    monkeypatch.setattr(cache, "_get_embedding", AsyncMock(return_value=np.array([1.0, 0.0])))
    await cache.redis_client.set("someone:else", "1")
    for word in ("a", "b", "c"):
        await _store(cache, _request(word))

    assert (await client_scope_client.get("/admin/cache")).status_code == 403
    assert (await admin_client.get("/admin/cache")).json() == {
        "status": "ok", "entries": 3, "ttl_seconds": 3600, "similarity_threshold": 0.9,
        "semantic_enabled": False}
    assert (await admin_client.delete("/admin/cache")).json() == {"deleted": 3}
    assert await cache.redis_client.keys("*") == [b"someone:else"]


# --- the index ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_index_is_bounded_and_expires(cache, monkeypatch):
    monkeypatch.setattr(cache_module, "MAX_INDEX_ENTRIES", 2)
    axes = iter(np.eye(4))
    monkeypatch.setattr(cache, "_get_embedding", AsyncMock(side_effect=lambda text: next(axes)))
    for word in ("a", "b", "c"):
        await _store(cache, _request(word))

    [index] = await cache.redis_client.keys(INDEX + "*")
    assert await cache.redis_client.zcard(index) == 2
    assert 0 < await cache.redis_client.ttl(index) <= cache.ttl

    monkeypatch.setattr(cache, "_get_embedding", AsyncMock(return_value=np.eye(4)[0]))
    assert await _lookup(cache, _request("like a")) == (None, 0.0)  # the oldest went
    monkeypatch.setattr(cache, "_get_embedding", AsyncMock(return_value=np.eye(4)[2]))
    assert await _lookup(cache, _request("like c")) == ("semantic", 1.0)


@pytest.mark.asyncio
async def test_expired_and_evicted_entries_leave_the_index(cache, monkeypatch):
    monkeypatch.setattr(cache, "_get_embedding", AsyncMock(return_value=np.array([1.0, 0.0])))
    client = cache.redis_client
    await _store(cache, _request("a"))
    [entry], [index] = await client.keys(ENTRY + "*"), await client.keys(INDEX + "*")

    await client.delete(entry)  # as maxmemory eviction would
    assert (await _lookup(cache, _request("b")))[0] is None
    assert await client.zcard(index) == 0

    await _store(cache, _request("a"))
    [member] = await client.zrange(index, 0, -1)
    await client.zadd(index, {member: time.time() - 1})
    assert await _lookup(cache, _request("b")) == (None, None)
    assert await client.zcard(index) == 0


# --- a dead Redis -------------------------------------------------------------

@pytest.mark.asyncio
async def test_dead_redis_costs_one_timeout_and_recovers(
    client_scope_client, admin_client, cache, upstream, monkeypatch
):
    async def hang(reader, writer):
        await reader.read()
        writer.close()

    silent = await asyncio.start_server(hang, "127.0.0.1", 0)
    port = silent.sockets[0].getsockname()[1]
    monkeypatch.setattr(cache_module.settings, "REDIS_URL", f"redis://127.0.0.1:{port}/0")
    dead = RedisCache().redis_client  # with the real timeouts
    alive = cache.redis_client
    monkeypatch.setattr(cache, "redis_client", dead)

    start = time.monotonic()
    for body in (BODY, STREAM, BODY, STREAM):
        resp = await client_scope_client.post(URL, json=body)
        assert resp.status_code == 200
        assert resp.headers["X-Cache"] == "BYPASS"
    assert time.monotonic() - start < 2
    assert (await client_scope_client.get("/health")).json()["cache"] == "unavailable"
    assert (await admin_client.get("/admin/cache")).json()["status"] == "unavailable"
    assert (await admin_client.delete("/admin/cache")).status_code == 503

    monkeypatch.setattr(cache, "redis_client", alive)
    monkeypatch.setattr(cache, "_redis_down_until", time.monotonic())  # the wait is over
    assert (await client_scope_client.get("/health")).json()["cache"] == "ok"
    await dead.aclose()
    silent.close()


# --- the real embedding model -------------------------------------------------

@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("GOOGLE_API_KEY"), reason="needs a live GOOGLE_API_KEY")
async def test_live_embeddings_fit_the_threshold(cache):
    """A trailing space stays above 0.9 and an unrelated prompt below it."""
    await _store(cache, _request("What is the meaning of life?"), _response("42"))
    assert (await _lookup(cache, _request("What is the meaning of life? ")))[0] == "semantic"
    assert (await _lookup(cache, _request("How do I bake a chocolate cake?")))[0] is None
