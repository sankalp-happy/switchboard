"""
Model aliases, fallback between providers and circuit breakers, end to end: the admin API,
router and adapters are real and only the network is mocked.
"""

import asyncio
import json
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest

from core import http
from core.config import settings
from core.database import get_db
from core.key_manager import key_manager
from core.metrics import BREAKER_OPEN, FALLBACKS
from core.schemas import ChatCompletionRequest, RouteTrace
from gateway import main as gateway_main
from routing import breaker as breaker_module
from routing.breaker import breakers
from routing.router import Router

HOSTS = {"api.groq.com": "groq", "generativelanguage.googleapis.com": "google",
         "api.anthropic.com": "anthropic", "api.mistral.test": "mistral"}
MESSAGES = [{"role": "user", "content": "hi"}]
GROQ = {"provider": "groq", "model": "llama"}
GOOGLE = {"provider": "google", "model": "gemini"}
ANTHROPIC = {"provider": "anthropic", "model": "claude"}


def _answer(request):
    """What a healthy OpenAI-compatible provider replies, streamed or not."""
    body = json.loads(request.content)
    if body.get("stream"):
        event = {"model": "reported", "choices": [
            {"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")
    return httpx.Response(200, json={
        "model": "reported", "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})


@pytest.fixture
def providers(mock_upstream):
    """
    Set how a provider behaves with `providers["groq"] = <Response, exception or function>`;
    the default is a normal answer. `providers.calls` lists (provider, model sent).
    """
    class Providers(dict):
        calls: list

    behaviour = Providers()
    behaviour.calls = []

    async def handler(request):
        name = HOSTS[request.url.host]
        behaviour.calls.append((name, json.loads(request.content)["model"]))
        reply = behaviour.get(name, _answer)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):  # a fresh copy: a response is used up once read
            return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)
        reply = reply(request)
        return await reply if asyncio.iscoroutine(reply) else reply

    mock_upstream(handler)
    return behaviour


@pytest.fixture
def clock(monkeypatch):
    """Moves the breakers' clock: `clock(31)` is 31 seconds later."""
    now = [1000.0]
    # Only the module's own `time`: asyncio reads time.monotonic() as well.
    monkeypatch.setattr(breaker_module, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def advance(seconds):
        now[0] += seconds
    return advance


async def _route(client, *targets, alias="fast", **extra):
    resp = await client.put(f"/admin/routes/{alias}", json={"targets": list(targets), **extra})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _keys(*names):
    return [await key_manager.add_key(name, f"key-{name}") for name in names]


async def _chat(client, model="fast", **extra):
    return await client.post(
        "/v1/chat/completions", json={"model": model, "messages": MESSAGES, **extra})


async def _states(client):
    health = (await client.get("/admin/health")).json()["providers"]
    return {p["provider"]: p for p in health}


# --- admin API ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_route_crud(admin_client):
    route = await _route(admin_client, {**GROQ, "provider": "Groq"}, {**GOOGLE, "weight": 3})
    assert route == {"alias": "fast", "strategy": "priority", "targets": [
        {**GROQ, "weight": 1}, {**GOOGLE, "weight": 3}]}
    assert (await admin_client.get("/admin/routes")).json() == {"routes": [route]}

    replaced = await _route(admin_client, GOOGLE, strategy="weighted")
    assert (await admin_client.get("/admin/routes")).json() == {"routes": [replaced]}

    assert (await admin_client.delete("/admin/routes/fast")).status_code == 200
    assert (await admin_client.delete("/admin/routes/fast")).status_code == 404
    assert (await admin_client.get("/admin/routes")).json() == {"routes": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("alias, body, status", [
    ("-x", {"targets": [GROQ]}, 422),
    ("a" * 65, {"targets": [GROQ]}, 422),
    ("a%0A", {"targets": [GROQ]}, 422),
    ("a%2Fb", {"targets": [GROQ]}, 404),
    ("x", {"targets": []}, 422),
    ("x", {"targets": [GROQ] * 11}, 422),
    ("x", {"targets": [{**GROQ, "provider": "nope"}]}, 400),
    ("x", {"targets": [{**GROQ, "model": " "}]}, 422),
    ("x", {"targets": [{**GROQ, "weight": 0}]}, 422),
    ("x", {"targets": [{**GROQ, "weight": 1001}]}, 422),
    ("x", {"targets": [{**GROQ, "extra": 1}]}, 422),
    ("x", {"targets": [GROQ], "extra": 1}, 422),
    ("x", {"targets": [GROQ], "strategy": "random"}, 422),
])
async def test_bad_route_is_rejected(admin_client, alias, body, status):
    assert (await admin_client.put(f"/admin/routes/{alias}", json=body)).status_code == status
    assert (await admin_client.get("/admin/routes")).json() == {"routes": []}


@pytest.mark.asyncio
async def test_routes_and_health_need_an_admin_token(client_scope_client):
    for method, path in [("GET", "/routes"), ("PUT", "/routes/x"), ("DELETE", "/routes/x"),
                         ("GET", "/health")]:
        resp = await client_scope_client.request(method, f"/admin{path}", json={"targets": [GROQ]})
        assert resp.status_code == 403, path


# --- which provider and model are meant ---------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("model, provider, expected", [
    ("llama", None, ("groq", "llama")),
    ("fast", None, (None, "fast")),
    ("fast", "google", ("google", "fast")),
    ("google/gemini", None, ("google", "gemini")),
    ("mistral/large", None, ("mistral", "large")),
    ("groq/openai/gpt-oss-120b", None, ("groq", "openai/gpt-oss-120b")),
    ("openai/gpt-oss-120b", None, ("groq", "openai/gpt-oss-120b")),
    ("google/gemini", "groq", ("groq", "google/gemini")),
    ("google/", None, ("groq", "google/")),
])
async def test_prepare(admin_client, model, provider, expected):
    await admin_client.post(
        "/admin/providers", json={"name": "mistral", "base_url": "https://api.mistral.test/v1"})
    await _route(admin_client, GROQ)
    request = ChatCompletionRequest(model=model, messages=MESSAGES, provider=provider)
    await Router("groq").prepare(request)
    assert (request.provider, request.model) == expected


@pytest.mark.asyncio
async def test_unknown_provider_is_a_400(client_scope_client, providers):
    resp = await _chat(client_scope_client, provider="nope")
    assert resp.status_code == 400
    assert "Unknown provider 'nope'" in resp.json()["error"]["message"]


@pytest.mark.asyncio
async def test_provider_without_keys_is_a_503(client_scope_client, providers):
    resp = await _chat(client_scope_client, "llama", provider="groq")
    assert resp.status_code == 503
    assert "No usable API key for provider 'groq'" in resp.json()["error"]["message"]


# --- fallback -----------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
@pytest.mark.parametrize("failure", [
    httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.Response(503),
    httpx.Response(429), httpx.Response(401), httpx.Response(404), None,
], ids=["network", "timeout", "5xx", "429", "401", "404", "no_keys"])
async def test_falls_back_to_the_next_target(admin_client, providers, failure, stream):
    await _route(admin_client, GROQ, GOOGLE)
    await _keys("google", *(["groq"] if failure else []))
    providers["groq"] = failure
    fallbacks = FALLBACKS.labels(from_provider="groq", to_provider="google")._value
    before = fallbacks.get()

    resp = await _chat(admin_client, stream=stream)

    assert resp.status_code == 200
    assert '"reported"' in resp.text
    assert resp.headers["X-Provider"] == "google"
    # Each target gets its own model name.
    assert providers.calls == ([("groq", "llama")] if failure else []) + [("google", "gemini")]
    assert fallbacks.get() == before + 1


@pytest.mark.asyncio
async def test_falls_back_when_a_parameter_is_unsupported(admin_client, providers):
    await _route(admin_client, ANTHROPIC, GROQ)
    await _keys("anthropic", "groq")
    resp = await _chat(admin_client, seed=7)
    assert resp.status_code == 200
    assert providers.calls == [("groq", "llama")]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [400, 422])
async def test_the_callers_mistake_does_not_fall_back(admin_client, providers, status, stream):
    await _route(admin_client, GROQ, GOOGLE)
    await _keys("groq", "groq", "google")
    providers["groq"] = httpx.Response(status, json={"error": {"message": "bad schema"}})
    resp = await _chat(admin_client, stream=stream)
    assert resp.status_code == status
    assert resp.json()["error"]["message"] == "bad schema"
    assert len(providers.calls) == 1


@pytest.mark.asyncio
async def test_no_fallback_after_the_first_chunk(admin_client, providers):
    await _route(admin_client, GROQ, GOOGLE)
    await _keys("groq", "google")
    cut_off = {"choices": [{"index": 0, "delta": {"content": "par"}}]}
    providers["groq"] = httpx.Response(200, content=f"data: {json.dumps(cut_off)}\n\n")
    resp = await _chat(admin_client, stream=True)
    assert "upstream_error" in resp.text and "[DONE]" not in resp.text
    assert providers.calls == [("groq", "llama")]


@pytest.mark.asyncio
@pytest.mark.parametrize("groq, google, status, retry_after", [
    (429, 503, 429, "20"),
    (503, 429, 429, "20"),
    (404, 503, 404, None),
    (401, 503, 502, None),  # never a 401: the caller would blame its own token
    (503, None, 502, None),
])
async def test_most_useful_error_wins(admin_client, providers, groq, google, status, retry_after):
    await _route(admin_client, GROQ, GOOGLE)
    await _keys("groq", *(["google"] if google else []))
    headers = {"Retry-After": "20"}
    providers["groq"] = httpx.Response(groq, headers=headers if groq == 429 else {})
    providers["google"] = httpx.Response(google or 200, headers=headers if google == 429 else {})
    resp = await _chat(admin_client)
    assert resp.status_code == status
    assert resp.headers.get("Retry-After") == retry_after


@pytest.mark.asyncio
async def test_trace_and_request_after_a_fallback(admin_client, providers):
    await _route(admin_client, GROQ, GOOGLE)
    _, _, google_key = await _keys("groq", "groq", "google")
    providers["groq"] = httpx.Response(500)
    request = ChatCompletionRequest(model="fast", messages=MESSAGES)
    before, trace = request.model_dump(exclude_unset=True), RouteTrace()

    await Router().route_request(request, trace)

    assert (trace.provider, trace.provider_model, trace.key_id, trace.attempts) == (
        "google", "gemini", google_key, 3)
    assert trace.usage["prompt_tokens"] == 5
    assert request.model_dump(exclude_unset=True) == before  # the cache key is made from it


@pytest.mark.asyncio
async def test_deleting_a_provider_leaves_the_other_targets_working(admin_client, providers):
    await admin_client.post(
        "/admin/providers", json={"name": "mistral", "base_url": "https://api.mistral.test/v1"})
    await _route(admin_client, {"provider": "mistral", "model": "large"}, GROQ)
    await _keys("mistral", "groq")
    await admin_client.delete("/admin/providers/mistral")
    assert (await _chat(admin_client)).status_code == 200
    assert providers.calls == [("groq", "llama")]


@pytest.mark.asyncio
async def test_weighted_route(admin_client, providers):
    await _route(admin_client, {**GROQ, "weight": 1}, {**GOOGLE, "weight": 1000},
                 strategy="weighted")
    request = ChatCompletionRequest(model="fast", messages=MESSAGES)
    orders = Counter([tuple(p for p, _ in await Router()._targets(request)) for _ in range(300)])
    assert orders[("google", "groq")] > 250  # expected: 299.7
    assert set(orders) <= {("google", "groq"), ("groq", "google")}


# --- circuit breaker ----------------------------------------------------------

async def _open_groq(client, providers, failure=httpx.Response(503)):
    await _route(client, GROQ, GOOGLE)
    await _keys("groq", "google")
    providers["groq"] = failure
    for _ in range(settings.BREAKER_FAILURES):
        assert (await _chat(client)).status_code == 200
    providers.calls.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.Response(503), httpx.ReadTimeout("slow")])
async def test_breaker_opens_probes_and_closes(admin_client, providers, clock, failure):
    await _open_groq(admin_client, providers, failure)
    groq = (await _states(admin_client))["groq"]
    assert groq == {"provider": "groq", "state": "open", "retry_in_seconds": 30.0,
                    "consecutive_failures": settings.BREAKER_FAILURES}
    assert BREAKER_OPEN.labels(provider="groq")._value.get() == 1

    await _chat(admin_client)
    assert providers.calls == [("google", "gemini")]  # groq was skipped

    clock(settings.BREAKER_COOLDOWN_SECONDS)
    assert (await _states(admin_client))["groq"]["state"] == "half_open"
    await _chat(admin_client)  # the probe fails, so it opens again
    assert (await _states(admin_client))["groq"]["state"] == "open"

    clock(settings.BREAKER_COOLDOWN_SECONDS)
    providers.pop("groq")
    providers.calls.clear()
    await _chat(admin_client)
    assert providers.calls == [("groq", "llama")]
    assert (await _states(admin_client))["groq"] == {
        "provider": "groq", "state": "closed", "retry_in_seconds": 0, "consecutive_failures": 0}
    assert BREAKER_OPEN.labels(provider="groq")._value.get() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 429])
async def test_a_4xx_never_opens_the_breaker(admin_client, providers, status):
    await _open_groq(admin_client, providers, httpx.Response(status))
    assert (await _states(admin_client))["groq"]["state"] == "closed"


@pytest.mark.asyncio
async def test_open_breakers_are_ignored_when_nothing_else_is_left(admin_client, providers, clock):
    await _open_groq(admin_client, providers)
    providers.pop("groq")
    providers["google"] = httpx.Response(503)
    assert (await _chat(admin_client)).headers["X-Provider"] == "groq"
    assert providers.calls == [("google", "gemini"), ("groq", "llama")]


@pytest.mark.asyncio
async def test_every_key_of_a_lone_provider_is_tried(admin_client, providers):
    """The breaker opens part-way through, but there is no other target to prefer."""
    await _keys(*["groq"] * (settings.BREAKER_FAILURES + 2))
    providers["groq"] = httpx.Response(503)
    resp = await _chat(admin_client, "llama")
    assert resp.status_code == 502
    assert len(providers.calls) == settings.BREAKER_FAILURES + 2
    assert f"{settings.BREAKER_FAILURES + 2} attempt(s) failed" in resp.json()["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_one_probe_at_a_time_and_an_abandoned_one_is_released(
    admin_client, providers, clock, stream
):
    await _open_groq(admin_client, providers)
    clock(settings.BREAKER_COOLDOWN_SECONDS)
    probing = asyncio.Event()

    async def hang(request):
        probing.set()
        await asyncio.Event().wait()

    providers["groq"] = hang
    request = ChatCompletionRequest(model="fast", messages=MESSAGES, stream=stream)
    router = gateway_main.router
    probe = asyncio.create_task(
        anext(router.stream_request(request)) if stream else router.route_request(request))
    await asyncio.wait_for(probing.wait(), 5)

    assert (await _chat(admin_client)).headers["X-Provider"] == "google"
    probe.cancel()  # the client goes away
    await asyncio.wait({probe})

    providers.pop("groq")
    assert (await _chat(admin_client)).headers["X-Provider"] == "groq"
    assert breakers["groq"].state == "closed"


# --- keys and connections -----------------------------------------------------

@pytest.mark.asyncio
async def test_undecryptable_key_does_not_fail_the_request(admin_client, providers):
    broken, _ = await _keys("groq", "groq")
    db = await get_db()
    await db.execute("UPDATE api_keys SET api_key_encrypted = 'x' WHERE id = ?", (broken,))
    await db.commit()
    assert (await _chat(admin_client, "llama")).status_code == 200


@pytest.mark.asyncio
async def test_providers_share_one_client_without_cookies(admin_client, providers):
    cookies = []

    def reply(request):
        cookies.append(request.headers.get("cookie"))
        answer = _answer(request)
        answer.headers["set-cookie"] = "session=secret; Path=/"
        return answer

    providers["groq"] = reply
    await _keys("groq")
    await _chat(admin_client, "llama")
    shared = http.client()
    await _chat(admin_client, "llama", stream=True)
    assert http.client() is shared
    assert cookies == [None, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("message, status, still_enabled", [
    ("API key not valid. Please pass a valid API key.", 200, False),
    ("Unknown model 'API key not valid'", 400, True),  # quotes the caller
])
async def test_googles_400_for_a_bad_key_moves_to_the_next_key(
    admin_client, providers, message, status, still_enabled
):
    first, _ = [await key_manager.add_key("google", k) for k in ("a", "b")]
    rejection = httpx.Response(400, json=[{"error": {"code": 400, "message": message}}])
    providers["google"] = lambda request: (
        rejection if request.headers["authorization"] == "Bearer a" else _answer(request))
    response = await admin_client.post(
        "/v1/chat/completions", json={"model": "google/gemini", "messages": MESSAGES})
    assert response.status_code == status
    [key] = [k for k in await key_manager.list_keys() if k["id"] == first]
    assert bool(key["is_enabled"]) is still_enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("losses, status", [(1, 200), (2, 502)])
async def test_a_lost_connection_is_retried_once_with_the_same_key(
    client_scope_client, providers, losses, status
):
    await _keys("groq")
    left = [httpx.RemoteProtocolError("Server disconnected")] * losses

    def reply(request):
        if left:
            raise left.pop()
        return _answer(request)

    providers["groq"] = reply
    assert (await _chat(client_scope_client, "groq/llama")).status_code == status
    assert len(providers.calls) == 2
    assert breakers["groq"].failures == losses - 1


@pytest.mark.asyncio
async def test_a_target_that_said_retry_later_is_left_alone(admin_client, providers):
    await _keys("groq", "google")
    await _route(admin_client, GROQ, GOOGLE)
    providers["groq"] = httpx.Response(429, headers={"Retry-After": "30"})
    for _ in range(3):
        assert (await _chat(admin_client)).headers["X-Provider"] == "google"
    assert Counter(name for name, _ in providers.calls) == {"groq": 1, "google": 3}

    providers["google"] = httpx.Response(503)  # with nothing else left it is tried after all
    assert (await _chat(admin_client)).status_code == 429
    assert providers.calls[-1][0] == "groq"
