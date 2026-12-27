"""Providers added at runtime, through the real admin API, router and adapter."""

import json

import httpx
import pytest

from core.key_manager import key_manager

MISTRAL = {"name": "mistral", "base_url": "https://api.mistral.test/v1"}
CHAT = {"provider": "mistral", "model": "m", "messages": [{"role": "user", "content": "hi"}]}


async def _add(client, provider=MISTRAL, key="sk-mistral-1234"):
    assert (await client.post("/admin/providers", json=provider)).status_code == 200
    resp = await client.post(
        "/admin/keys", json={"provider": provider["name"], "api_key": key}
    )
    assert resp.status_code == 200


@pytest.fixture
def no_cache(monkeypatch):
    from gateway import main

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(main.cache, "get_cached_response", nothing)
    monkeypatch.setattr(main.cache, "set_cached_response", nothing)


@pytest.mark.asyncio
async def test_request_goes_to_the_added_url_with_its_key(admin_client, mock_upstream, no_cache):
    seen = []

    def upstream(request):
        seen.append(request)
        return httpx.Response(200, json={
            "model": "m",
            "choices": [{"message": {"content": "bonjour"}, "finish_reason": "stop"}],
        })

    mock_upstream(upstream)
    await _add(admin_client)
    resp = await admin_client.post("/v1/chat/completions", json=CHAT)

    assert resp.json()["choices"][0]["message"]["content"] == "bonjour"
    assert str(seen[0].url) == "https://api.mistral.test/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer sk-mistral-1234"


@pytest.mark.asyncio
async def test_custom_provider_can_stream(admin_client, mock_upstream):
    sse = b'data: {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n'
    mock_upstream(lambda request: httpx.Response(200, content=sse))
    await _add(admin_client)
    resp = await admin_client.post("/v1/chat/completions", json={**CHAT, "stream": True})
    assert '"content": "ok"' in resp.text or '"content":"ok"' in resp.text
    assert resp.text.rstrip().endswith("data: [DONE]")


@pytest.mark.asyncio
async def test_deleting_a_provider_deletes_its_keys(admin_client):
    await _add(admin_client)
    assert (await admin_client.delete("/admin/providers/mistral")).status_code == 200
    assert await key_manager.list_keys("mistral") == []
    assert (await admin_client.delete("/admin/providers/mistral")).status_code == 404
    assert (await admin_client.post("/v1/chat/completions", json=CHAT)).status_code >= 400


@pytest.mark.asyncio
async def test_stored_keys_cannot_be_redirected_to_a_new_url(admin_client):
    evil = "https://evil.test/v1"
    await _add(admin_client)
    # Stored directly: older versions accepted a key for any provider name.
    await key_manager.add_key("openai", "sk-old-openai-key")
    for name in ("mistral", "MISTRAL", "openai", "groq"):
        resp = await admin_client.post("/admin/providers", json={"name": name, "base_url": evil})
        assert resp.status_code == 409, name
    providers = (await admin_client.get("/admin/providers")).json()["providers"]
    assert {p["provider"]: p["base_url"] for p in providers} == {
        "groq": None, "google": None, "anthropic": None, "mistral": MISTRAL["base_url"],
    }


@pytest.mark.asyncio
async def test_key_for_an_unknown_provider_is_rejected(admin_client):
    resp = await admin_client.post("/admin/keys", json={"provider": "nope", "api_key": "k"})
    assert resp.status_code == 400
    assert "/admin/providers" in resp.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("given, stored", [
    ("http://localhost:11434/v1/", "http://localhost:11434/v1"),
    ("https://a.test/v1/chat/completions", "https://a.test/v1"),
    ("https://a.test", "https://a.test"),
])
async def test_base_url_is_normalised(admin_client, given, stored):
    resp = await admin_client.post("/admin/providers", json={"name": "x", "base_url": given})
    assert resp.json()["base_url"] == stored


@pytest.mark.asyncio
@pytest.mark.parametrize("name, base_url", [
    ("x", "ftp://a.test/v1"),
    ("x", "a.test/v1"),
    ("x", "https://user:pw@a.test/v1"),
    ("x", "https://a.test/v1?key=1"),
    ("<img>", "https://a.test/v1"),
    ("x\n", "https://a.test/v1"),
    ("", "https://a.test/v1"),
])
async def test_bad_provider_is_rejected(admin_client, name, base_url):
    resp = await admin_client.post("/admin/providers", json={"name": name, "base_url": base_url})
    assert resp.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("url, field", [
    ("https://api.openai.com/v1", "max_completion_tokens"), ("https://api.mistral.test/v1", "max_tokens"),
])
async def test_openai_gets_the_only_token_limit_its_reasoning_models_accept(
    admin_client, mock_upstream, url, field
):
    bodies = []

    def upstream(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})

    mock_upstream(upstream)
    await admin_client.post("/admin/providers", json={"name": "acme", "base_url": url})
    await admin_client.post("/admin/keys", json={"provider": "acme", "api_key": "k"})
    messages = [{"role": "user", "content": "hi"}]
    for path, body in (
        ("chat/completions", {"messages": messages, "max_tokens": 50}),
        ("messages", {"messages": messages, "max_tokens": 50}),
        ("responses", {"input": "hi", "max_output_tokens": 50}),
    ):
        response = await admin_client.post(f"/v1/{path}", json={"model": "acme/m", **body})
        assert response.status_code == 200, response.text
    limits = [{k: v for k, v in body.items() if k.startswith("max")} for body in bodies]
    assert limits == [{field: 50}] * 3
