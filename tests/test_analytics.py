"""The request log, prices, and the admin endpoints that report on them."""

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from prometheus_client import REGISTRY

from cache.redis_client import CacheHit
from core import pricing, request_log
from core.config import settings
from core.database import get_db, init_db
from core.key_manager import key_manager
from core.schemas import ChatCompletionResponse, RequestRecord
from gateway import main as gateway_main

pytestmark = pytest.mark.asyncio


def ago(**delta) -> str:
    return request_log.timestamp(datetime.now(timezone.utc) - timedelta(**delta))


async def record(**fields) -> dict:
    """Log one request and return its row."""
    await request_log.record(RequestRecord(**{
        "created_at": ago(), "request_id": "r1", "endpoint": "/v1/chat/completions",
        "caller_id": "key:1", "caller_name": "app", "client_key_id": 1,
        "model": "m", "provider": "acme", "provider_model": "m",
        "status": "success", "http_status": 200, "stream": False, "cache": "MISS",
        "prompt_tokens": 1000, "completion_tokens": 500, "latency_ms": 10, "attempts": 1,
        **fields,
    }))
    cursor = await (await get_db()).execute("SELECT * FROM request_log ORDER BY id DESC LIMIT 1")
    return dict(await cursor.fetchone())


@pytest_asyncio.fixture(autouse=True)
async def prices(clean_db):
    """An empty log, and one price: acme/m costs $2 in and $10 out per million tokens."""
    db = await get_db()
    await pricing.list_prices()  # seeds the defaults
    await db.execute("DELETE FROM request_log")
    await db.execute("DELETE FROM model_prices")
    await db.commit()
    await pricing.set_price("acme", "m", 2, 10)
    yield
    await db.execute("DELETE FROM request_log")
    await db.commit()


# ---- cost ----

async def test_cost(prices):
    assert await pricing.cost("acme", "m", 1000, 500) == pytest.approx(0.007)
    assert (await record())["cost_usd"] == pytest.approx(0.007)


async def test_prompt_cache_prices(prices):
    """prompt_tokens is the total: 1000 = 600 read + 300 written + 100 plain."""
    tokens = {"cached_tokens": 600, "cache_write_tokens": 300}
    # No prices for them: everything at $2.
    assert (await record(**tokens))["cost_usd"] == pytest.approx(0.007)
    await pricing.set_price("acme", "m", 2, 10, 0.1, 2.5)
    row = await record(**tokens)
    # 100 * 2 + 600 * 0.1 + 300 * 2.5 + 500 * 10 = 6010 millionths
    assert row["cost_usd"] == pytest.approx(0.00601)
    assert (row["prompt_tokens"], row["cached_tokens"], row["cache_write_tokens"]) == (1000, 600, 300)
    await pricing.set_price("acme", "m", 2, 10, 0)  # free is not the same as unset
    assert await pricing.cost("acme", "m", 1000, 0, 1000) == 0


async def test_unknown_price_is_null_not_zero():
    assert await pricing.cost("acme", "other", 1000, 500) is None
    assert await pricing.cost("other", "m", 1000, 500) is None
    row = await record(provider_model="other")
    assert row["cost_usd"] is None and row["saved_usd"] is None


@pytest.mark.parametrize("model, known", [
    ("m-20260101", True), ("m-2026-01-01", True),
    ("m-mini-20260101", False), ("m-mini", False), ("m-2", False), ("m-8192", False),
    ("m-20269999", False), ("m-20260101-preview", False), ("m20260101", False), ("M", False),
])
async def test_only_a_release_date_may_follow_a_priced_name(model, known):
    assert (await pricing.cost("acme", model, 1, 1) is not None) == known


async def test_exact_name_beats_the_undated_one():
    await pricing.set_price("acme", "m-20260101", 100, 100)
    assert await pricing.cost("acme", "m-20260101", 1_000_000, 0) == 100
    assert await pricing.cost("acme", "m-20260202", 1_000_000, 0) == 2


async def test_cache_hit_costs_nothing_and_saves_the_price():
    row = await record(cache="HIT", attempts=0)
    assert row["cost_usd"] == 0
    assert row["saved_usd"] == pytest.approx(0.007)
    row = await record(cache="HIT", attempts=0, provider_model="other")
    assert row["cost_usd"] == 0 and row["saved_usd"] is None


async def test_a_refused_request_is_free_but_missing_usage_is_unknown():
    none = {"prompt_tokens": 0, "completion_tokens": 0}
    refused = await record(**none, status="rejected", http_status=429, attempts=0, provider=None)
    assert refused["cost_usd"] == 0
    assert (await record(**none, status="error", http_status=502))["cost_usd"] == 0
    assert (await record(**none, status="cancelled", stream=True))["cost_usd"] is None
    assert (await record(**none))["cost_usd"] is None


async def test_defaults_are_seeded_once():
    """Prices the operator deleted or changed must survive a restart."""
    db = await get_db()
    await db.execute("DELETE FROM model_prices")
    await db.execute("PRAGMA user_version = 0")
    await db.commit()
    pricing._prices = None
    assert len(await pricing.list_prices()) == len(pricing.DEFAULT_PRICES)

    provider, model, *_ = pricing.DEFAULT_PRICES[0]
    changed_provider, changed_model, *_ = pricing.DEFAULT_PRICES[1]
    await pricing.delete_price(provider, model)
    await pricing.set_price(changed_provider, changed_model, 42, 42)
    pricing._prices = None  # what a restart does
    assert await pricing.cost(provider, model, 1, 1) is None
    assert await pricing.cost(changed_provider, changed_model, 1_000_000, 0) == 42


async def test_a_database_of_an_earlier_version_is_upgraded():
    """It gets the new columns, and cache prices only next to list prices nobody changed."""
    (kept, changed, deleted) = pricing.DEFAULT_PRICES[-3:]
    db = await get_db()
    try:
        await db.executescript("""
            DROP TABLE model_prices;
            CREATE TABLE model_prices (provider TEXT NOT NULL, model TEXT NOT NULL,
                input_per_mtok REAL NOT NULL, output_per_mtok REAL NOT NULL,
                PRIMARY KEY (provider, model));
            ALTER TABLE request_log DROP COLUMN cached_tokens;
            ALTER TABLE request_log DROP COLUMN cache_write_tokens;
            PRAGMA user_version = 1;
        """)
        await db.execute("INSERT INTO model_prices VALUES (?, ?, ?, ?)", kept[:4])
        await db.execute("INSERT INTO model_prices VALUES (?, ?, 42, 42)", changed[:2])
        await db.commit()
        pricing._prices = None
        await init_db()
        await init_db()

        listed = {p["model"]: tuple(p.values()) for p in await pricing.list_prices()}
        assert listed == {kept[1]: kept, changed[1]: (*changed[:2], 42, 42, None, None)}
        assert deleted[1] not in listed
        assert (await record(cached_tokens=7))["cached_tokens"] == 7

        # An operator who then clears a cache price does not get it back.
        await pricing.set_price(*kept[:4])
        pricing._prices = None
        assert (await pricing.find(*kept[:2])).cached_input_per_mtok is None
    finally:
        pricing._prices = None


async def test_prices_are_not_queried_per_request(monkeypatch):
    await pricing.cost("acme", "m", 1, 1)
    monkeypatch.setattr(pricing, "get_db", None)
    assert await pricing.cost("acme", "m", 1, 1) is not None


async def test_spend_counts_one_client_from_a_moment_on():
    await record(created_at=ago(days=2))
    since = ago(days=1)
    await record(created_at=since)
    await record()
    await record(client_key_id=2)
    await record(provider_model="unpriced")
    assert await request_log.spend_usd(1, since) == pytest.approx(0.014)
    assert await request_log.spend_usd(99, since) == 0


# ---- record ----

@pytest.mark.parametrize("error, secret", [
    ("Incorrect API key provided: sk-proj-abc***xyz. See the docs", "abc"),
    ("Client error for url 'https://x.test/v1?key=AIzaSyD-1234_abc&alt=sse'", "SyD"),
    ('{"headers": {"Authorization": "Bearer opaque.secret/value"}}', "opaque"),
    ("bad header x-api-key: hunter2", "hunter2"),
    ("GROQ_API_KEY=hunter2 is not valid", "hunter2"),
    ("no access for 0123456789abcdef0123456789abcdef today", "0123456789abcdef"),
    ("refused " + "x" * 480 + " gsk_ab1", "ab1"),
    ("{'code': 'tool_use_failed', 'failed_generation': 'Dear Ada, ...'}", "Ada"),
])
async def test_errors_are_stored_without_secrets(error, secret):
    stored = (await record(status="error", error=error))["error"]
    assert secret not in stored
    assert "[redacted]" in stored


async def test_ordinary_errors_stay_readable():
    text = "max_tokens: 9000 is above the limit of claude-haiku-4-5-20251001 (HTTP 400)"
    assert (await record(status="error", error=text))["error"] == text


async def test_record_never_raises(monkeypatch, caplog):
    async def broken():
        raise RuntimeError("disk full")
    monkeypatch.setattr(request_log, "get_db", broken)
    await request_log.record(RequestRecord(
        created_at=ago(), request_id="lost", endpoint="e", caller_id="c", caller_name="c",
        model="m", status="success", http_status=200, stream=False, cache="MISS", latency_ms=1,
    ))
    assert "lost" in caplog.text


async def test_metrics_never_use_a_model_name_from_the_caller():
    def spent(model):
        return REGISTRY.get_sample_value(
            "switchboard_cost_usd_total", {"provider": "acme", "model": model}
        )
    before = spent("m") or 0
    await record(provider_model="m-20260101")
    await record(provider_model="made-up", ttft_ms=120)
    assert spent("m") - before == pytest.approx(0.007)
    assert spent("m-20260101") is None and spent("made-up") is None
    assert REGISTRY.get_sample_value(
        "switchboard_time_to_first_token_seconds_count", {"provider": "acme"}
    ) >= 1


async def test_a_request_through_the_gateway_is_priced(client_scope_client, mock_upstream):
    await key_manager.add_key("groq", "gsk_test", "k")
    await pricing.set_price("groq", "m", 2, 10)
    mock_upstream(lambda request: httpx.Response(200, json={
        "model": "m", "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
    }))
    body = {"model": "m", "provider": "groq", "messages": [{"role": "user", "content": "q"}]}
    assert (await client_scope_client.post("/v1/chat/completions", json=body)).status_code == 200
    cursor = await (await get_db()).execute("SELECT * FROM request_log")
    [row] = await cursor.fetchall()
    assert row["cost_usd"] == pytest.approx(0.007)


async def test_a_cache_hit_through_the_gateway_shows_the_saving(client_scope_client, monkeypatch):
    async def cached(slot):
        response = ChatCompletionResponse(
            id="1", created=1, model="m", choices=[],
            usage={"prompt_tokens": 1000, "completion_tokens": 500},
        )
        return CacheHit(response, provider="groq", provider_model="m")
    monkeypatch.setattr(gateway_main.cache, "get_cached_response", cached)
    await pricing.set_price("groq", "m", 2, 10)
    body = {"model": "m", "provider": "groq", "messages": [{"role": "user", "content": "q"}]}
    assert (await client_scope_client.post("/v1/chat/completions", json=body)).status_code == 200
    cursor = await (await get_db()).execute("SELECT * FROM request_log")
    [row] = await cursor.fetchall()
    assert (row["cost_usd"], row["saved_usd"]) == (0, pytest.approx(0.007))


# ---- retention ----

async def test_retention_deletes_only_old_rows(monkeypatch):
    monkeypatch.setattr(request_log, "DELETE_BATCH", 2)
    monkeypatch.setattr(settings, "REQUEST_LOG_RETENTION_DAYS", 30)
    for _ in range(5):
        await record(created_at=ago(days=31))
    await record(created_at=ago(days=29), request_id="keep")
    assert await request_log.delete_expired() == 5
    cursor = await (await get_db()).execute("SELECT request_id FROM request_log")
    assert [row[0] for row in await cursor.fetchall()] == ["keep"]

    monkeypatch.setattr(settings, "REQUEST_LOG_RETENTION_DAYS", 0)
    assert await request_log.delete_expired() == 0


# ---- GET /admin/analytics ----

async def test_analytics_totals(admin_client):
    for latency in range(1, 21):
        await record(latency_ms=latency, caller_name="big")
    await record(cache="HIT", latency_ms=0.1, attempts=0)
    # Without a price of their own, cached tokens cost what the others do.
    await (await get_db()).execute("UPDATE request_log SET cached_tokens = 5 WHERE cache = 'HIT'")
    await record(status="error", http_status=502, latency_ms=9999, provider="other",
                 prompt_tokens=0, completion_tokens=0)
    await record(status="rejected", http_status=429, provider=None, provider_model=None,
                 model="typo", prompt_tokens=0, completion_tokens=0, attempts=0)
    await record(provider_model="unpriced", model="alias", latency_ms=1000, caller_name="big")
    await record(created_at=ago(hours=25))  # too old

    body = (await admin_client.get("/admin/analytics")).json()
    assert (body["hours"], body["bucket"]) == (24, "hour")
    assert body["totals"] == {
        "requests": 24, "errors": 1, "rejected": 1, "cache_hits": 1,
        "prompt_tokens": 22_000, "cached_tokens": 5, "completion_tokens": 11_000,
        "cost_usd": pytest.approx(0.14), "saved_usd": pytest.approx(0.007),
        "unpriced_requests": 1, "latency_p50_ms": 11, "latency_p95_ms": 20,
    }
    for name in ("requests", "errors", "cache_hits", "cost_usd"):
        assert sum(b[name] for b in body["series"]) == pytest.approx(body["totals"][name])
    assert sum(b["tokens"] for b in body["series"]) == 33_000

    assert body["by_model"] == [
        {"name": "m", "requests": 22, "errors": 1, "tokens": 31_500,
         "cost_usd": pytest.approx(0.14)},
        {"name": "typo", "requests": 1, "errors": 0, "tokens": 0, "cost_usd": 0},
        {"name": "unpriced", "requests": 1, "errors": 0, "tokens": 1500, "cost_usd": None},
    ]
    assert [(r["name"], r["requests"], r["errors"]) for r in body["by_provider"]] == [
        ("acme", 22, 0), ("other", 1, 1)]
    assert [(r["name"], r["requests"]) for r in body["by_client"]] == [("big", 21), ("app", 3)]


async def test_analytics_of_an_empty_log(admin_client):
    body = (await admin_client.get("/admin/analytics?hours=1")).json()
    assert body["totals"]["requests"] == 0 and body["totals"]["cost_usd"] == 0
    assert body["totals"]["latency_p50_ms"] is None
    assert body["by_model"] == []


@pytest.mark.parametrize("hours, bucket, seconds", [
    (1, "minute", 60), (2, "minute", 60), (3, "hour", 3600), (72, "hour", 3600),
    (73, "day", 86400), (2160, "day", 86400),
])
async def test_series_has_no_gaps(admin_client, hours, bucket, seconds):
    await record(created_at=ago(hours=hours, seconds=-30))
    await record()
    body = (await admin_client.get(f"/admin/analytics?hours={hours}")).json()
    assert body["bucket"] == bucket
    times = [datetime.fromisoformat(b["bucket"].replace("Z", "+00:00")) for b in body["series"]]
    assert {(b - a).total_seconds() for a, b in zip(times, times[1:])} == {seconds}
    assert len(times) in (hours * 3600 // seconds + 1, hours * 3600 // seconds + 2)
    assert times[-1] <= datetime.now(timezone.utc) < times[-1] + timedelta(seconds=2 * seconds)
    assert sum(b["requests"] for b in body["series"][:2]) == 1
    assert sum(b["requests"] for b in body["series"]) == 2


async def test_top_lists_stop_at_twenty(admin_client):
    for i in range(25):
        await record(provider_model=f"m{i}")
    body = (await admin_client.get("/admin/analytics")).json()
    assert len(body["by_model"]) == 20


# ---- GET /admin/requests ----

async def test_requests_are_paged_newest_first(admin_client):
    for i in range(5):
        await record(request_id=f"r{i}", stream=i == 4)
    seen, before = [], ""
    while before is not None:
        page = (await admin_client.get(f"/admin/requests?limit=2&before_id={before}")).json()
        assert len(page["requests"]) <= 2
        seen += page["requests"]
        before = page["next_before_id"]
    assert [row["request_id"] for row in seen] == ["r4", "r3", "r2", "r1", "r0"]
    assert seen[0]["stream"] is True and seen[1]["stream"] is False


async def test_request_filters(admin_client):
    await record(request_id="a", model="alias", provider_model="m")
    await record(request_id="b", provider="other", provider_model="x", model="x")
    await record(request_id="c", status="error", caller_name="cron", model="y", provider_model="y")

    async def ids(**params):
        response = await admin_client.get("/admin/requests", params=params)
        return [row["request_id"] for row in response.json()["requests"]]
    assert await ids(provider="other") == ["b"]
    assert await ids(status="error") == ["c"]
    assert await ids(client="cron") == ["c"]
    assert await ids(model="alias") == await ids(model="m") == ["a"]
    assert await ids(provider="acme", status="success") == ["a"]
    assert await ids(status="", provider="", model="", client="", before_id="") == ["c", "b", "a"]


@pytest.mark.parametrize("name", ["provider", "model", "client"])
async def test_filters_are_values_not_sql(admin_client, name):
    await record()
    for attack in ("' OR '1'='1", "x'; DROP TABLE request_log; --", "%", "m\" OR 1=1 --"):
        response = await admin_client.get("/admin/requests", params={name: attack})
        assert response.status_code == 200 and response.json()["requests"] == []
    assert len((await admin_client.get("/admin/requests")).json()["requests"]) == 1


@pytest.mark.parametrize("path", [
    "analytics?hours=0", "analytics?hours=2161", "analytics?hours=1;DROP",
    "requests?limit=0", "requests?limit=501", "requests?before_id=0", "requests?before_id=x",
    f"requests?before_id={2**63}", "requests?status=' OR 1=1", "requests?model=" + "x" * 201,
])
async def test_bad_parameters_are_rejected(admin_client, path):
    assert (await admin_client.get(f"/admin/{path}")).status_code == 422


# ---- /admin/prices ----

async def test_price_crud(admin_client):
    price = {"provider": "Acme", "model": "openai/new", "input_per_mtok": 1, "output_per_mtok": 3}
    unset = {"cached_input_per_mtok": None, "cache_write_per_mtok": None}
    stored = {**price, "provider": "acme", **unset}
    response = await admin_client.put("/admin/prices", json=price)
    assert (response.status_code, response.json()) == (200, stored)
    assert await pricing.cost("acme", "openai/new", 1_000_000, 0) == 1

    await admin_client.put("/admin/prices", json={**price, "input_per_mtok": 5})
    assert await pricing.cost("acme", "openai/new", 1_000_000, 0) == 5
    listed = (await admin_client.get("/admin/prices")).json()["prices"]
    assert listed == [
        {"provider": "acme", "model": "m", "input_per_mtok": 2, "output_per_mtok": 10,
         **unset},
        {**stored, "input_per_mtok": 5},
    ]

    cache = {"cached_input_per_mtok": 0.5, "cache_write_per_mtok": 1.25}
    response = await admin_client.put("/admin/prices", json={**price, **cache})
    assert response.json() == {**stored, **cache}
    assert (await admin_client.get("/admin/prices")).json()["prices"][1] == {**stored, **cache}

    params = {"provider": "acme", "model": "openai/new"}
    assert (await admin_client.delete("/admin/prices", params=params)).status_code == 200
    assert await pricing.cost("acme", "openai/new", 1, 1) is None
    assert (await admin_client.delete("/admin/prices", params=params)).status_code == 404


@pytest.mark.parametrize("change", [
    '"input_per_mtok": -1', '"input_per_mtok": Infinity', '"input_per_mtok": NaN',
    '"input_per_mtok": null', '"cached_input_per_mtok": -1', '"model": " "', '"provider": "<b>"',
])
async def test_bad_prices_are_rejected(admin_client, change):
    body = '{"provider": "acme", "model": "x", "input_per_mtok": 1, "output_per_mtok": 1, %s}'
    response = await admin_client.put("/admin/prices", content=body % change,
                                      headers={"Content-Type": "application/json"})
    assert response.status_code == 422


# ---- auth ----

@pytest.mark.parametrize("method, path", [
    ("GET", "analytics"), ("GET", "requests"), ("GET", "prices"),
    ("PUT", "prices"), ("DELETE", "prices?provider=acme&model=m"),
])
async def test_only_admins_get_in(raw_client, client_scope_client, method, path):
    body = {"provider": "acme", "model": "m", "input_per_mtok": 0, "output_per_mtok": 0}
    kwargs = {"json": body} if method == "PUT" else {}
    assert (await raw_client.request(method, f"/admin/{path}", **kwargs)).status_code == 401
    response = await client_scope_client.request(method, f"/admin/{path}", **kwargs)
    assert response.status_code == 403
    assert await pricing.cost("acme", "m", 1_000_000, 0) == 2


async def test_dashboard_is_valid():
    with open("grafana/dashboards/switchboard.json") as f:
        panels = json.load(f)["panels"]
    assert len({p["title"] for p in panels}) == len(panels)
    queries = " ".join(t["expr"] for p in panels for t in p["targets"])
    for metric in ("cost_usd_total", "requests_total", "time_to_first_token_seconds_bucket",
                   "fallbacks_total", "breaker_open"):
        assert f"switchboard_{metric}" in queries
