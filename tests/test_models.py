"""GET /v1/models and POST /v1/embeddings, with only the providers' network mocked."""

import json

import httpx
import pytest

from core import database, request_log, routes
from core.database import get_usage_stats
from core.key_manager import key_manager
from gateway import limits, models


@pytest.fixture(autouse=True)
def fresh_lists():
    models._lists.clear()


def _data(*ids, **extra):
    return httpx.Response(200, json={"data": [{"id": i, "created": 7} for i in ids], **extra})


def _upstream(request):
    if request.url.host == "api.groq.com":
        return _data("llama")
    if request.url.host == "generativelanguage.googleapis.com":
        return _data("models/gemini")
    assert request.headers["x-api-key"] and request.headers["anthropic-version"]
    if "after_id" in request.url.params:
        return _data("claude-b", has_more=False, last_id="claude-b")
    return _data("claude-a", has_more=True, last_id="claude-a")


async def _ids(client):
    response = await client.get("/v1/models")
    assert response.status_code == 200
    return [model["id"] for model in response.json()["data"]]


# --- models -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_lists_aliases_and_every_providers_models(client_scope_client, mock_upstream, monkeypatch):
    async def list_routes():
        return [{"alias": "fast", "strategy": "priority", "targets": []},
                {"alias": "secret", "strategy": "priority", "targets": []}]
    monkeypatch.setattr(routes, "list_routes", list_routes)
    monkeypatch.setattr(limits, "model_allowed", lambda caller, provider, model:
                        (provider, model) not in [(None, "secret"), ("groq", "llama")])
    for provider in ("groq", "google", "anthropic"):
        await key_manager.add_key(provider, "k")
    mock_upstream(_upstream)

    assert await _ids(client_scope_client) == [
        "fast", "anthropic/claude-a", "anthropic/claude-b", "google/gemini"]
    one = await client_scope_client.get("/v1/models/google/gemini")
    assert one.json() == {
        "id": "google/gemini", "object": "model", "created": 7, "owned_by": "google"}
    hidden = await client_scope_client.get("/v1/models/groq/llama")
    assert (hidden.status_code, hidden.json()["error"]["code"]) == (404, "model_not_found")


@pytest.mark.asyncio
async def test_lists_are_cached_and_outlive_a_failure(client_scope_client, mock_upstream, monkeypatch):
    calls, now = [], [1000.0]
    monkeypatch.setattr(models.time, "monotonic", lambda: now[0])
    for provider in ("groq", "google"):
        await key_manager.add_key(provider, "k")
    disabled = await key_manager.add_key("anthropic", "k")
    await key_manager.toggle_key(disabled, enabled=False)

    def upstream(request):
        calls.append(request.url.host)
        if request.url.host == "api.groq.com" and len(calls) > 2:
            raise httpx.ConnectError("down")
        return _upstream(request)

    mock_upstream(upstream)
    expected = ["google/gemini", "groq/llama"]
    assert await _ids(client_scope_client) == expected
    assert await _ids(client_scope_client) == expected
    assert len(calls) == 2
    now[0] += 601
    assert await _ids(client_scope_client) == expected  # groq from its last good list
    assert len(calls) == 4
    assert await _ids(client_scope_client) == expected  # and not asked again right away
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_models_need_a_token(raw_client):
    assert (await raw_client.get("/v1/models")).status_code == 401


# --- embeddings ---------------------------------------------------------------

VECTORS = {"object": "list", "data": [{"index": 0, "embedding": [0.1]}],
           "usage": {"prompt_tokens": 9, "total_tokens": 9}}


@pytest.fixture
def rows(monkeypatch):
    rows = []

    async def record(entry):
        rows.append(entry)
    monkeypatch.setattr(request_log, "record", record)
    return rows


async def _embed(client, **body):
    return await client.post("/v1/embeddings", json={"model": "e", "input": ["hi"], **body})


@pytest.mark.asyncio
async def test_embeddings_fail_over_and_are_accounted_for(client_scope_client, mock_upstream, rows):
    await database.add_provider("mistral", "https://api.mistral.test/v1")
    ids = {f"Bearer {k}": await key_manager.add_key("mistral", k) for k in ("a", "b", "c")}
    seen = []

    def upstream(request):
        seen.append(request)
        return [httpx.Response(429), httpx.Response(401),
                httpx.Response(200, json=VECTORS)][len(seen) - 1]

    mock_upstream(upstream)
    response = await _embed(client_scope_client, provider="mistral", dimensions=8)

    assert response.json() == VECTORS
    assert str(seen[0].url) == "https://api.mistral.test/v1/embeddings"
    assert json.loads(seen[0].content) == {"model": "e", "input": ["hi"], "dimensions": 8}
    limited, invalid, used = (ids[r.headers["authorization"]] for r in seen)
    keys = {k["id"]: k for k in await key_manager.list_keys()}
    assert keys[limited]["rate_limit_remaining_tokens"] == 0
    assert keys[invalid]["is_enabled"]  # it may only lack permission for embeddings
    stats = {s["key_id"]: s for s in await get_usage_stats(5)}
    assert (stats[used]["request_count"], stats[used]["total_tokens"]) == (1, 9)

    [row] = rows
    assert (row.endpoint, row.cache, row.status, row.http_status) == (
        "/v1/embeddings", "BYPASS", "success", 200)
    assert (row.provider, row.provider_model, row.key_id, row.attempts, row.prompt_tokens) == (
        "mistral", "e", used, 3, 9)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, reply, status, calls", [
    ("anthropic", None, 400, 0),
    ("groq", httpx.Response(400, json={"error": {"message": "bad input"}}), 400, 1),
    ("groq", httpx.Response(503), 502, 2),
])
async def test_embeddings_errors(
    client_scope_client, mock_upstream, rows, provider, reply, status, calls
):
    for key in ("a", "b"):
        await key_manager.add_key(provider, key)
    seen = []

    def upstream(request):
        seen.append(request)
        return reply

    mock_upstream(upstream)
    response = await _embed(client_scope_client, provider=provider)
    assert (response.status_code, len(seen)) == (status, calls)
    assert response.json()["error"]["message"]
    assert [row.http_status for row in rows] == [status]
