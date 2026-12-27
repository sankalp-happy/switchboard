"""Client tokens from the admin API: who gets in, and what the limits stop."""

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio

from core import client_keys
from core.database import get_db
from gateway import limits
from gateway.auth import Caller, require_client
from gateway.errors import GatewayError
from gateway.main import cache
from tests.conftest import TEST_CLIENT_TOKEN, _client

CHAT = {"model": "llama", "provider": "groq", "messages": [{"role": "user", "content": "hi"}]}
TOKENS_PER_REPLY = 10


@pytest.fixture
def clock(monkeypatch):
    """The clock of the rate limits, starting with nothing used. Set clock[0] to move it."""
    now = [1000.0]
    monkeypatch.setattr(limits, "_now", lambda: now[0])
    monkeypatch.setattr(limits, "_last_sweep", 0.0)
    limits._requests.clear()
    limits._tokens.clear()
    return now


@pytest_asyncio.fixture
async def admin(admin_client, mock_upstream, monkeypatch, clock):
    """An admin client, with a working fake provider behind the gateway."""
    async def miss(*args):
        return None, -1.0

    async def skip(*args):
        return None

    monkeypatch.setattr(cache, "get_cached_response", miss)
    monkeypatch.setattr(cache, "set_cached_response", skip)
    mock_upstream(lambda request: httpx.Response(200, json={
        "id": "x", "created": 1, "model": "llama",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": TOKENS_PER_REPLY},
    }))
    db = await get_db()
    await db.execute("DELETE FROM client_keys")
    await db.execute("DELETE FROM request_log")
    await db.commit()
    await admin_client.post("/admin/keys", json={"provider": "groq", "api_key": "gsk-test"})
    return admin_client


async def _create(admin, **fields) -> dict:
    resp = await admin.post("/admin/clients", json={"name": "app", **fields})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _chat(client: dict, **fields) -> httpx.Response:
    async with _client({"Authorization": f"Bearer {client['token']}"}) as c:
        return await c.post("/v1/chat/completions", json={**CHAT, **fields})


async def _spend(client: dict, cost: float | None, when: datetime) -> None:
    db = await get_db()
    await db.execute(
        "INSERT INTO request_log (created_at, request_id, endpoint, caller_id, caller_name, "
        "client_key_id, model, status, http_status, stream, cache, cost_usd, latency_ms) "
        "VALUES (?, 'r', '/v1', 'c', 'c', ?, 'm', 'success', 200, 0, 'MISS', ?, 1)",
        (client_keys.timestamp(when), client["id"], cost),
    )
    await db.commit()


# ---- who gets in ---------------------------------------------------------

@pytest.mark.asyncio
async def test_a_client_token_opens_v1_but_never_admin(admin):
    client = await _create(admin)
    assert (await _chat(client)).status_code == 200
    async with _client({"Authorization": f"Bearer {client['token']}"}) as c:
        for path in ("/admin/clients", "/admin/keys", "/metrics", "/openapi.json"):
            assert (await c.get(path)).status_code == 403, path
        assert (await c.post("/admin/clients", json={"name": "x"})).status_code == 403


@pytest.mark.asyncio
async def test_only_a_hash_is_stored_and_the_token_is_shown_once(admin):
    client = await _create(admin)
    token = client["token"]
    assert token.startswith("sb-") and len(token) == 46

    row = dict(await (await (await get_db()).execute("SELECT * FROM client_keys")).fetchone())
    assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(row)
    assert token.startswith(row["token_prefix"]) and len(row["token_prefix"]) < 12

    listed = (await admin.get("/admin/clients")).text
    assert token not in listed and row["token_hash"] not in listed


@pytest.mark.asyncio
async def test_disabled_expired_deleted_and_unknown_tokens_are_refused(admin):
    client = await _create(admin)
    url = f"/admin/clients/{client['id']}"

    await admin.patch(url, json={"is_enabled": False})
    assert (await _chat(client)).status_code == 403
    await admin.patch(url, json={"is_enabled": True})
    assert (await _chat(client)).status_code == 200

    now = datetime.now(timezone.utc)
    await admin.patch(url, json={"expires_at": (now - timedelta(seconds=1)).isoformat()})
    assert (await _chat(client)).status_code == 403
    # Later in UTC, although the local time it is written in looks earlier.
    later = (now + timedelta(minutes=5)).astimezone(timezone(timedelta(hours=-8)))
    await admin.patch(url, json={"expires_at": later.isoformat()})
    assert (await _chat(client)).status_code == 200

    assert (await admin.delete(url)).status_code == 200
    assert (await _chat(client)).status_code == 403
    assert (await admin.delete(url)).status_code == 404
    assert (await _chat({"token": "sb-unknown"})).status_code == 403


@pytest.mark.asyncio
async def test_a_database_error_authorises_nobody_but_env_tokens_still_work(admin, monkeypatch):
    client = await _create(admin)

    async def broken():
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(client_keys, "get_db", broken)
    assert (await _chat(client)).status_code == 503
    assert (await require_client(f"Bearer {TEST_CLIENT_TOKEN}")).id.startswith("env:")


@pytest.mark.asyncio
async def test_a_token_with_non_ascii_characters_is_refused_not_a_crash(admin):
    async with _client({"Authorization": "Bearer tök".encode("latin-1")}) as c:
        assert (await c.post("/v1/chat/completions", json=CHAT)).status_code == 403
        assert (await c.get("/admin/clients")).status_code == 403


@pytest.mark.asyncio
async def test_caller_is_fully_populated_and_last_used_is_written_once_a_minute(admin):
    client = await _create(
        admin, rpm_limit=5, tpm_limit=6, budget_usd=7.5, budget_period="day", allowed_models=["a*"]
    )
    header = f"Bearer {client['token']}"
    assert await require_client(header) == Caller(
        id=f"key:{client['id']}", name="app", client_key_id=client["id"],
        rpm_limit=5, tpm_limit=6, budget_usd=7.5, budget_period="day", allowed_models=("a*",),
    )
    db = await get_db()
    writes = db.total_changes
    await require_client(header)
    assert db.total_changes == writes

    old = client_keys.timestamp(datetime.now(timezone.utc) - timedelta(minutes=2))
    await db.execute("UPDATE client_keys SET last_used_at = ?", (old,))
    await require_client(header)
    assert (await client_keys.get(client["id"]))["last_used_at"] > old


# ---- limits --------------------------------------------------------------

@pytest.mark.asyncio
async def test_concurrent_requests_cannot_pass_the_rpm_limit(admin, clock):
    client = await _create(admin, rpm_limit=5)
    replies = await asyncio.gather(*(_chat(client) for _ in range(20)))
    assert sorted(r.status_code for r in replies) == [200] * 5 + [429] * 15

    refused = next(r for r in replies if r.status_code == 429)
    assert refused.headers["Retry-After"] == "60"
    assert refused.json()["error"]["code"] == "rate_limit_exceeded"

    clock[0] += 59.5
    assert (await _chat(client)).headers["Retry-After"] == "1"
    clock[0] += 1
    assert (await _chat(client)).status_code == 200


@pytest.mark.asyncio
async def test_a_lowered_rpm_limit_applies_at_once_with_the_right_retry_after(admin, clock):
    client = await _create(admin, rpm_limit=3)
    for _ in range(3):
        assert (await _chat(client)).status_code == 200
        clock[0] += 10
    # Used at 0, 10 and 20; it is now 30. One slot under a limit of 2 frees at 70.
    await admin.patch(f"/admin/clients/{client['id']}", json={"rpm_limit": 2})
    assert (await _chat(client)).headers["Retry-After"] == "40"
    clock[0] += 40
    assert (await _chat(client)).status_code == 200


@pytest.mark.asyncio
async def test_tpm_counts_the_tokens_of_finished_requests(admin, clock):
    client = await _create(admin, tpm_limit=TOKENS_PER_REPLY + 1)
    assert (await _chat(client)).status_code == 200
    clock[0] += 20
    assert (await _chat(client)).status_code == 200  # 10 used, still below 11
    refused = await _chat(client)
    assert refused.status_code == 429
    assert refused.json()["error"]["type"] == "tokens"
    assert refused.headers["Retry-After"] == "40"  # when the first reply's tokens expire
    clock[0] += 40
    assert (await _chat(client)).status_code == 200


@pytest.mark.asyncio
async def test_quiet_callers_are_forgotten(clock):
    for i in range(50):
        caller = Caller(id=f"key:{i}", name="x", rpm_limit=5, tpm_limit=5)
        await limits.check(caller, _request())
        limits.settle(caller, 3)
    clock[0] += 61
    await limits.check(Caller(id="key:new", name="x", rpm_limit=5), _request())
    assert set(limits._requests) == {"key:new"} and not limits._tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("period", ["day", "month"])
async def test_budget_counts_only_priced_requests_of_this_period(admin, period):
    client = await _create(admin, budget_usd=1.0, budget_period=period)
    other = await _create(admin)
    now = datetime.now(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "month":
        start = start.replace(day=1)

    await _spend(client, 50, start - timedelta(milliseconds=1))
    await _spend(client, None, now)
    await _spend(client, 0.6, start)
    await _spend(other, 50, now)
    assert (await _chat(client)).status_code == 200

    await _spend(client, 0.4, now)
    refused = await _chat(client)
    assert refused.status_code == 429
    assert refused.json()["error"]["type"] == "insufficient_quota"
    listed = (await admin.get("/admin/clients")).json()["clients"]
    assert listed[0]["spent_usd"] == pytest.approx(1.0)

    await admin.patch(f"/admin/clients/{client['id']}", json={"budget_usd": None})
    assert (await _chat(client)).status_code == 200


def _request(model="llama", provider="groq"):
    return limits.ChatCompletionRequest(model=model, provider=provider, messages=[])


@pytest.mark.parametrize("allowed, provider, model, expected", [
    ((), "groq", "llama", True),
    (("llama",), "groq", "llama", True),
    (("llama",), "groq", "llama-2", False),
    (("Llama",), "groq", "llama", False),
    (("groq/*",), "groq", "llama", True),
    (("groq/*",), "google", "llama", False),
    (("x", "claude-*"), "anthropic", "claude-opus", True),
    (("groq/meta/*",), "groq", "meta/llama", True),
    (("groq/*",), "openrouter", "groq/llama", False),
    (("fast",), None, "fast", True),
    (("groq/*",), None, "fast", False),
    (("None/*",), None, "fast", False),
])
def test_model_rules(allowed, provider, model, expected):
    caller = Caller(id="key:1", name="x", allowed_models=allowed)
    assert limits.model_allowed(caller, provider, model) is expected


@pytest.mark.asyncio
async def test_a_forbidden_model_is_a_403_that_uses_no_quota(clock):
    caller = Caller(id="key:1", name="x", rpm_limit=1, allowed_models=("llama",))
    with pytest.raises(GatewayError) as refused:
        await limits.check(caller, _request("other"))
    assert refused.value.status == 403
    await limits.check(caller, _request("llama"))


# ---- admin API -----------------------------------------------------------

@pytest.mark.asyncio
async def test_patch_tells_absent_from_null(admin):
    client = await _create(
        admin, rpm_limit=5, tpm_limit=6, budget_usd=7, allowed_models=["a"],
        expires_at="2099-01-01T02:00:00+02:00",
    )
    assert client.pop("token")
    assert client["expires_at"] == "2099-01-01T00:00:00.000Z"
    url = f"/admin/clients/{client['id']}"

    assert (await admin.patch(url, json={})).json() == client
    renamed = (await admin.patch(url, json={"name": " new "})).json()
    assert renamed == {**client, "name": "new"}

    nulls = dict.fromkeys(("rpm_limit", "tpm_limit", "budget_usd", "allowed_models", "expires_at"))
    cleared = (await admin.patch(url, json=nulls)).json()
    assert cleared == {**renamed, **nulls, "allowed_models": []}

    for field in ("name", "is_enabled", "budget_period"):
        assert (await admin.patch(url, json={field: None})).status_code == 422, field
    assert (await admin.patch("/admin/clients/999999", json={"name": "x"})).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"name": "  "}, {"name": "x" * 65}, {"rpm_limit": 0}, {"tpm_limit": -1}, {"rpm_limit": 10**20},
    {"budget_usd": 0}, {"budget_period": "week"}, {"allowed_models": [""]},
    {"expires_at": "2099-01-01T00:00:00"}, {"expires_at": "0001-01-01T00:00:00+14:00"},
    {"rpm_limt": 5}, {"token": "sb-chosen"},
])
async def test_invalid_clients_are_refused(admin, bad):
    assert (await admin.post("/admin/clients", json={"name": "app", **bad})).status_code == 422
    client = await _create(admin)
    assert (await admin.patch(f"/admin/clients/{client['id']}", json=bad)).status_code == 422
