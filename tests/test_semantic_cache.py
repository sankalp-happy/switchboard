"""
What the cache may answer with, checked without a server or credentials: the embedding call
and Redis are both faked, so these run on any machine. tests/test_cache.py covers the HTTP
behaviour and a real Redis.

    request ──► identical entry? ──yes──► exact hit
                      │ no
                      ▼
          same caller, scope, history and numbers?
                      │ yes
                      ▼
          cosine(question, cached) >= 0.9 ──yes──► semantic hit
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from cache.redis_client import RedisCache
from core.schemas import ChatCompletionRequest, ChatCompletionResponse
from gateway import main as gateway_main

# Two unit vectors at a known angle. The cosine with _BASE is exactly the first component,
# because _BASE is the x-axis unit vector.
_BASE = np.array([1.0, 0.0])
_NEAR = np.array([0.95, np.sqrt(1 - 0.95**2)])  # above the 0.9 gate
_FAR = np.array([0.50, np.sqrt(1 - 0.50**2)])   # below it


class _FakeRedis:
    """Just enough of a Redis for the lookup and the store. A pipeline runs at once."""

    def __init__(self):
        self.data, self.indexes = {}, {}

    async def get(self, key):
        return self.data.get(key)

    async def setex(self, key, ttl, value):
        self.data[key] = value.encode()

    def pipeline(self):
        return _FakePipeline(self.indexes)


class _FakePipeline:
    def __init__(self, indexes):
        self.indexes, self.results = indexes, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    def zadd(self, key, members):
        self.indexes.setdefault(key, {}).update(members)

    def zrange(self, key, start, end):
        self.results.append(list(self.indexes.get(key, {})))

    def zremrangebyscore(self, *args):
        self.results.append(0)

    def zremrangebyrank(self, *args):
        pass

    def expire(self, *args):
        pass

    async def execute(self):
        return self.results


def _cache(*embeddings):
    """A cache on a fake Redis. `embeddings` are returned in order, one per call."""
    cache = RedisCache()
    cache.redis_client = _FakeRedis()
    cache._get_embedding = AsyncMock(side_effect=embeddings)
    return cache


def _response(content="42", finish_reason="stop"):
    return ChatCompletionResponse(
        id="test-123", created=int(time.time()), model="m",
        choices=[{"index": 0, "message": {"role": "assistant", "content": content},
                  "finish_reason": finish_reason}],
        usage={},
    )


def _request(content="hi", system=None, **extra):
    messages = [{"role": "system", "content": system}] if system else []
    return ChatCompletionRequest(**{
        "model": "m", "provider": "groq", **extra,
        "messages": [*messages, {"role": "user", "content": content}],
    })


async def _store(cache, request, response=None, caller="alice"):
    await cache.set_cached_response(cache.slot(request, caller), response or _response(), "groq", "m")


async def _lookup(cache, request, caller="alice"):
    """Returns (hit type or None, similarity or None)."""
    slot = cache.slot(request, caller)
    hit = await cache.get_cached_response(slot)
    return hit and hit.type, slot.similarity


@pytest.mark.asyncio
@pytest.mark.parametrize("vector, expected, similarity", [
    (_NEAR, "semantic", 0.95), (_FAR, None, 0.50),
], ids=["near", "far"])
async def test_threshold(vector, expected, similarity):
    cache = _cache(_BASE, vector)
    await _store(cache, _request("a question"))
    hit, seen = await _lookup(cache, _request("another wording"))
    assert hit == expected
    assert seen == pytest.approx(similarity, abs=1e-6)


@pytest.mark.asyncio
async def test_no_caller_is_answered_from_anothers_entries():
    cache = _cache(_BASE, _BASE, _BASE)
    await _store(cache, _request("a question"), caller="alice")

    assert await _lookup(cache, _request("a question"), caller="bob") == (None, None)
    assert await _lookup(cache, _request("another wording"), caller="bob") == (None, None)
    assert (await _lookup(cache, _request("a question"), caller="alice"))[0] == "exact"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"model": "big-model"}, {"provider": "google"}, {"temperature": 0.1},
    {"system": "Answer in French."}, {"content": "What is 17 * 24?"}, {"system": None},
], ids=["model", "provider", "temperature", "system_prompt", "numbers", "no_system_prompt"])
async def test_only_the_wording_of_the_question_may_differ(change):
    """Every embedding here is the same, so nothing but the keys can keep these apart."""
    base = {"content": "What is 17 * 23?", "system": "Answer in English.", "temperature": 0.9}
    cache = _cache(_BASE, _BASE, _BASE)
    await _store(cache, _request(**base))

    assert (await _lookup(cache, _request(**{**base, "content": "17 * 23 is?"})))[0] == "semantic"
    assert await _lookup(cache, _request(**{**base, **change})) == (None, None)


@pytest.mark.asyncio
async def test_the_question_is_embedded_once_per_request():
    cache = _cache(_BASE)
    slot = cache.slot(_request(), "alice")
    assert await cache.get_cached_response(slot) is None
    await cache.set_cached_response(slot, _response(), "groq", "m")
    assert cache._get_embedding.await_count == 1

    cache = _cache(None)  # failing counts too: the store must not wait for it again
    slot = cache.slot(_request(), "alice")
    assert await cache.get_cached_response(slot) is None
    await cache.set_cached_response(slot, _response(), "groq", "m")
    assert cache._get_embedding.await_count == 1


@pytest.mark.asyncio
async def test_identical_requests_hit_without_embeddings():
    """No GOOGLE_API_KEY: the configuration most people run."""
    cache = RedisCache()
    cache.redis_client = _FakeRedis()
    assert cache.genai_client is None
    await _store(cache, _request())
    assert await _lookup(cache, _request()) == ("exact", None)
    assert await _lookup(cache, _request("hi!")) == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", ["length", "content_filter", "tool_calls", None])
async def test_only_finished_answers_are_stored(finish_reason):
    cache = _cache(_BASE)
    await _store(cache, _request(), _response(finish_reason=finish_reason))
    assert cache.redis_client.data == {}


@pytest.mark.asyncio
async def test_a_slow_embedding_service_is_a_miss_and_is_then_left_alone(monkeypatch):
    monkeypatch.setattr("cache.redis_client.EMBEDDING_TIMEOUT_SECONDS", 0.01)
    calls = []

    async def embed_content(**kwargs):
        calls.append(kwargs)
        await asyncio.sleep(10)

    cache = RedisCache()
    cache.genai_client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(embed_content=embed_content)))
    assert await cache._get_embedding("x") is None
    assert await cache._get_embedding("x") is None
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_omitted_provider_shares_the_cache_with_the_explicit_default(
    client_scope_client, monkeypatch
):
    from core.schemas import ProviderResult
    monkeypatch.setattr(gateway_main.cache, "redis_client", _FakeRedis())
    monkeypatch.setattr(gateway_main.cache, "_redis_down_until", 0)
    monkeypatch.setattr(gateway_main.router, "route_request", AsyncMock(
        return_value=ProviderResult(response=_response(), provider="groq")))
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}

    async def x_cache(**extra):
        resp = await client_scope_client.post("/v1/chat/completions", json={**body, **extra})
        return resp.headers["X-Cache"]

    assert await x_cache() == "MISS"
    assert await x_cache(provider=gateway_main.router.provider_name) == "HIT"
    assert await x_cache(provider="anthropic") == "MISS"


def test_changing_an_alias_retires_its_old_answers():
    cache, request = RedisCache(), _request()
    old, new = ({"targets": [{"provider": "groq", "model": m}]} for m in ("a", "b"))
    assert cache.slot(request, "x", old).digest == cache.slot(request, "x", old).digest
    assert cache.slot(request, "x", old).digest != cache.slot(request, "x", new).digest
    assert cache.slot(request, "x", old).index_key != cache.slot(request, "x", new).index_key
