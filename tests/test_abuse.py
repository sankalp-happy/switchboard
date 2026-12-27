"""What a hostile or careless caller must not be able to do to the gateway or its limits."""

import asyncio
import json

import httpx
import pytest

from core import pricing
from core.database import get_db
from core.key_manager import key_manager
from gateway import limits
from gateway.auth import Caller
from gateway.completions import ChunkStream, RequestLog
from gateway.errors import GatewayError
from gateway.main import MAX_BODY_BYTES, app
from tests.conftest import _client
from tests.test_clients import CHAT, _chat, _create, _request, admin, clock  # noqa: F401


def _chunk(text: str, finish=None) -> str:
    choice = {"index": 0, "delta": {"content": text}, "finish_reason": finish}
    return f"data: {json.dumps({'id': 'x', 'choices': [choice]})}\n\n"


@pytest.mark.asyncio
async def test_hanging_up_on_a_stream_does_not_make_it_free(admin, mock_upstream):  # noqa: F811
    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                yield _chunk("word" * 100).encode()
                await asyncio.sleep(0)

    mock_upstream(lambda _: httpx.Response(200, stream=Endless()))
    await pricing.set_price("groq", "llama", 1, 1)
    client = await _create(admin, budget_usd=1.0, tpm_limit=5000)

    body = json.dumps({**CHAT, "stream": True}).encode()
    sent, asked = 0, False

    async def receive():
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": body}
        while sent < 2000:
            await asyncio.sleep(0)
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal sent
        sent += len(message.get("body", b""))

    scope = {
        "type": "http", "method": "POST", "path": "/v1/chat/completions", "raw_path": b"",
        "query_string": b"", "http_version": "1.1", "scheme": "http", "asgi": {"version": "3.0"},
        "headers": [(b"authorization", f"Bearer {client['token']}".encode()),
                    (b"content-type", b"application/json")],
    }

    await asyncio.wait_for(app(scope, receive, send), 10)

    db = await get_db()
    [row] = await (await db.execute("SELECT * FROM request_log")).fetchall()
    assert (row["status"], row["usage_estimated"]) == ("cancelled", 1)
    assert row["prompt_tokens"] == 1 and row["completion_tokens"] >= 100
    assert row["cost_usd"] > 0
    assert limits._tokens[f"key:{client['id']}"].total == row["prompt_tokens"] + row["completion_tokens"]
    assert not limits._held


@pytest.mark.asyncio
async def test_a_burst_cannot_spend_a_budget_many_times(admin, mock_upstream):  # noqa: F811
    calls = 0

    async def slow(_):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={
            "id": "x", "created": 1, "model": "llama", "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})

    mock_upstream(slow)
    await pricing.set_price("groq", "llama", 0, 10)  # 1000 tokens are $0.01
    for fields in ({"budget_usd": 0.03}, {"tpm_limit": 2500}):
        calls = 0
        client = await _create(admin, **fields)
        answers = await asyncio.gather(*(_chat(client) for _ in range(20)))
        assert calls == 3, fields
        refused = [a for a in answers if a.status_code == 429]
        assert len(refused) == 17 and refused[0].headers["Retry-After"] == "1"
        assert (await _chat(client)).status_code == 200  # what was held is free again
    assert not limits._held


@pytest.mark.asyncio
async def test_a_budget_covers_only_models_with_a_price(admin):  # noqa: F811
    await pricing.set_price("groq", "llama", 1, 1)
    client = await _create(admin, budget_usd=1.0)
    assert (await _chat(client)).status_code == 200
    refused = await _chat(client, model="models/llama")
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "model_not_priced")

    await admin.put("/admin/routes/mixed", json={"targets": [
        {"provider": "groq", "model": "llama"}, {"provider": "groq", "model": "free"}]})
    assert (await _chat(client, model="mixed", provider=None)).status_code == 403
    assert (await _chat(await _create(admin), model="free")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value, allowed", [
    ("models", ["other"], False), ("route", "fallback", False),
    ("service_tier", "priority", False), ("service_tier", "auto", True), ("models", None, True),
    ("speed", "fast", False),
])
async def test_restricted_tokens_cannot_steer_the_provider(clock, field, value, allowed):  # noqa: F811
    request = _request().model_copy(update={field: value})
    request.__pydantic_extra__ = {field: value}
    await limits.check(Caller(id="key:1", name="x"), request)
    restricted = Caller(id="key:2", name="x", allowed_models=("llama",))
    if allowed:
        return await limits.check(restricted, request)
    with pytest.raises(GatewayError) as refused:
        await limits.check(restricted, request)
    assert (refused.value.status, refused.value.error["param"]) == (400, field)


@pytest.mark.asyncio
@pytest.mark.parametrize("chunked", [False, True])
async def test_a_huge_body_is_refused_without_a_token(raw_client, chunked):
    async def chunks():
        for _ in range(MAX_BODY_BYTES // 2**20 + 1):
            yield b" " * 2**20

    body = chunks() if chunked else b" " * (MAX_BODY_BYTES + 1)
    response = await raw_client.post(
        "/v1/chat/completions", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 413


@pytest.mark.asyncio
async def test_made_up_methods_leave_no_metrics(admin_client):
    assert (await admin_client.request("BREW", "/health")).status_code == 405
    assert "BREW" not in (await admin_client.get("/metrics")).text


@pytest.mark.asyncio
@pytest.mark.parametrize("status, stream", [(500, False), (403, False), (500, True)])
async def test_errors_name_neither_keys_nor_internal_addresses(
    client_scope_client, mock_upstream, status, stream
):
    await key_manager.add_key("groq", "gsk-secret0")
    mock_upstream(lambda r: httpx.Response(
        status, json={"error": {"message": f"bad: {r.headers['authorization']}"}}))
    response = await client_scope_client.post("/v1/chat/completions", json={**CHAT, "stream": stream})
    assert response.status_code == (502 if status == 500 else status)
    assert "secret0" not in response.text and "api.groq.com" not in response.text
    db = await get_db()
    row = await (await db.execute("SELECT error FROM request_log ORDER BY id DESC")).fetchone()
    assert row["error"] and row["error"] in response.json()["error"]["message"]


@pytest.mark.asyncio
async def test_odd_input_is_a_client_error(client_scope_client, mock_upstream):
    await key_manager.add_key("groq", "k")
    mock_upstream(lambda _: httpx.Response(200, json={"data": []}))
    response = await client_scope_client.post(
        "/v1/embeddings", json={"model": "groq/e", "input": "x", "messages": [], "n": 500})
    assert response.status_code == 200
    long_name = await client_scope_client.post("/v1/chat/completions", json={**CHAT, "model": "m" * 201})
    assert long_name.status_code == 400 and long_name.json()["error"]["param"] == "model"
    for path, extra in (("/v1/messages", {"max_tokens": 5}), ("/v1/messages/count_tokens", {})):
        body = {"model": "m" * 201, "messages": CHAT["messages"], **extra}
        assert (await client_scope_client.post(path, json=body)).status_code in (400, 422)


def test_text_of_every_kind_is_counted():
    log = RequestLog(_request(), Caller(id="x", name="x"), "/", None)
    stream = ChunkStream({}, None, log)
    stream._add({"choices": [{"delta": {"role": "assistant", "reasoning": "abc", "tool_calls": [
        {"index": 0, "id": "skipped", "type": "function", "function": {"arguments": "é"}}]}}]})
    assert log.received_bytes == 5


@pytest.mark.asyncio
async def test_native_claude_streams_are_counted_and_cannot_be_steered(admin, mock_upstream):  # noqa: F811
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 7, "output_tokens": 1}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "a" * 400}},
    ]  # and then nothing: the connection drops
    mock_upstream(lambda _: httpx.Response(200, text="".join(
        f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)))
    await admin.post("/admin/keys", json={"provider": "anthropic", "api_key": "sk-ant"})
    await pricing.set_price("anthropic", "claude-x", 1, 1)
    client = await _create(admin, budget_usd=1.0)
    body = {"model": "anthropic/claude-x", "max_tokens": 9, "messages": CHAT["messages"]}
    async with _client({"x-api-key": client["token"]}) as c:
        assert "error" in (await c.post("/v1/messages", json={**body, "stream": True})).text
        assert (await c.post("/v1/messages", json={**body, "speed": "fast"})).status_code == 400
    db = await get_db()
    [row] = await (await db.execute("SELECT * FROM request_log")).fetchall()
    assert (row["prompt_tokens"], row["completion_tokens"], row["usage_estimated"]) == (7, 100, 1)


@pytest.mark.asyncio
async def test_an_answer_that_cannot_be_translated_is_logged_as_failed(admin, mock_upstream):  # noqa: F811
    call = {"id": "c", "type": "function", "function": {"name": "f", "arguments": "{bad"}}
    mock_upstream(lambda _: httpx.Response(200, json={
        "choices": [{"message": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}))
    body = {"model": "groq/llama", "max_tokens": 9, "messages": CHAT["messages"]}
    assert (await admin.post("/v1/messages", json=body)).status_code == 502
    db = await get_db()
    [row] = await (await db.execute("SELECT * FROM request_log")).fetchall()
    assert (row["status"], row["http_status"]) == ("error", 502)


@pytest.mark.asyncio
async def test_odd_usage_neither_locks_a_client_out_nor_loses_the_row(admin, mock_upstream):  # noqa: F811
    usage = {"prompt_tokens": 1, "completion_tokens": 2.5}
    mock_upstream(lambda _: httpx.Response(
        200, text=_chunk("hi", "stop") + f"data: {json.dumps({'choices': [], 'usage': usage})}\n\n"))
    client = await _create(admin, tpm_limit=1500)
    for _ in range(3):
        assert (await _chat(client, stream=True)).status_code == 200
    assert not limits._held
    db = await get_db()
    rows = await (await db.execute("SELECT completion_tokens FROM request_log")).fetchall()
    assert [row[0] for row in rows] == [2, 2, 2]


@pytest.mark.asyncio
async def test_the_prompt_counts_even_if_no_text_was_read(clock):  # noqa: F811
    caller = Caller(id="key:9", name="x", tpm_limit=5000)
    request = _request().model_copy(update={"messages": [
        limits.ChatCompletionRequest(**CHAT).messages[0].model_copy(update={"content": "a" * 400})]})
    log = RequestLog(request, caller, "/", None)
    log.held = await limits.check(caller, request)
    log.ttft_ms = 5.0  # a first chunk arrived, with nothing in it
    await log.write()
    assert limits._tokens["key:9"].total == 100 and not limits._held


@pytest.mark.asyncio
async def test_a_providers_odd_error_param_is_passed_on(client_scope_client, mock_upstream):
    await key_manager.add_key("groq", "k")
    mock_upstream(lambda _: httpx.Response(
        400, json={"error": {"message": "bad", "param": ["messages", 0]}}))
    response = await client_scope_client.post("/v1/chat/completions", json=CHAT)
    assert (response.status_code, response.json()["error"]["param"]) == (400, ["messages", 0])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_a_refusal_reaches_anthropic_clients_as_text(client_scope_client, mock_upstream, stream):
    await key_manager.add_key("groq", "k")
    part = {"content": None, "refusal": "I can't help."}
    choice = {"index": 0, "delta" if stream else "message": part, "finish_reason": "stop"}
    body = json.dumps({"choices": [choice]})
    mock_upstream(lambda _: httpx.Response(200, text=f"data: {body}\n\n" if stream else body))
    response = await client_scope_client.post("/v1/messages", json={
        "model": "groq/m", "max_tokens": 9, "stream": stream, "messages": CHAT["messages"]})
    assert response.status_code == 200 and "I can't help." in response.text
