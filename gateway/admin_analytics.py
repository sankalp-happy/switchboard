"""Admin API for the request log, spend and prices."""

from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, BeforeValidator, Field, StringConstraints

from core import database, pricing
from core.request_log import timestamp
from gateway.auth import require_admin

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


async def _reader():
    """
    A connection of its own: a long report on the shared one would hold up every request
    until it is done.
    """
    async with aiosqlite.connect(database.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        yield db


Reader = Annotated[aiosqlite.Connection, Depends(_reader)]


# ---- analytics ----

# name: (its length, how much of created_at names it, the rest of that timestamp)
_BUCKETS = {
    "minute": (timedelta(minutes=1), 16, ":00.000Z"),
    "hour": (timedelta(hours=1), 13, ":00:00.000Z"),
    "day": (timedelta(days=1), 10, "T00:00:00.000Z"),
}

_GROUPS = {
    # What was billed, so the targets behind an alias show up separately.
    "by_model": "COALESCE(provider_model, model)",
    "by_provider": "provider",
    "by_client": "caller_name",
}

# Nearest rank. Cache hits and failures would make the providers look faster than they are.
_PERCENTILES = """
    SELECT MIN(latency_ms) AS p50, MAX(latency_ms) AS p95 FROM (
        SELECT latency_ms, ROW_NUMBER() OVER (ORDER BY latency_ms) AS rank, COUNT(*) OVER () AS n
        FROM request_log WHERE created_at >= ? AND status = 'success' AND cache != 'HIT'
    ) WHERE rank IN ((n * 50 + 99) / 100, (n * 95 + 99) / 100)
"""


@router.get("/analytics")
async def analytics(db: Reader, hours: Annotated[int, Query(ge=1, le=2160)] = 24):
    """
    Totals, a time series, and the top models, providers and clients. Tokens include those
    of answers from the cache. In by_*, a cost of null means that no request had a price.
    """
    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=hours)
    since = timestamp(start)
    bucket = "minute" if hours <= 2 else "hour" if hours <= 72 else "day"
    step, length, rest = _BUCKETS[bucket]

    cursor = await db.execute(
        f"""
        SELECT substr(created_at, 1, {length}) AS bucket,
               COUNT(*) AS requests,
               SUM(status = 'error') AS errors,
               SUM(status = 'rejected') AS rejected,
               SUM(cache = 'HIT') AS cache_hits,
               SUM(prompt_tokens) AS prompt_tokens,
               SUM(cached_tokens) AS cached_tokens,
               SUM(completion_tokens) AS completion_tokens,
               TOTAL(cost_usd) AS cost_usd,
               TOTAL(saved_usd) AS saved_usd,
               SUM(cost_usd IS NULL) AS unpriced_requests
        FROM request_log WHERE created_at >= ? GROUP BY 1
        """,
        (since,),
    )
    rows = {row["bucket"]: dict(row) for row in await cursor.fetchall()}
    columns = [c[0] for c in cursor.description[1:]]
    totals = {name: sum(row[name] for row in rows.values()) for name in columns}

    cursor = await db.execute(_PERCENTILES, (since,))
    latency = await cursor.fetchone()
    totals |= {"latency_p50_ms": latency["p50"], "latency_p95_ms": latency["p95"]}

    series = []
    empty = dict.fromkeys(columns, 0)
    # The first bucket is cut off at `start`, so that the series adds up to the totals.
    at = datetime.fromisoformat((since[:length] + rest).replace("Z", "+00:00"))
    while at <= now:
        name = timestamp(at)
        row = rows.get(name[:length], empty)
        series.append({
            "bucket": name,
            "requests": row["requests"],
            "errors": row["errors"],
            "cache_hits": row["cache_hits"],
            "tokens": row["prompt_tokens"] + row["completion_tokens"],
            "cost_usd": row["cost_usd"],
        })
        at += step

    result = {"hours": hours, "bucket": bucket, "totals": totals, "series": series}
    for key, column in _GROUPS.items():
        cursor = await db.execute(
            f"""
            SELECT {column} AS name, COUNT(*) AS requests, SUM(status = 'error') AS errors,
                   SUM(prompt_tokens + completion_tokens) AS tokens, SUM(cost_usd) AS cost_usd
            FROM request_log WHERE created_at >= ? AND {column} IS NOT NULL
            GROUP BY 1 ORDER BY requests DESC, name LIMIT 20
            """,
            (since,),
        )
        result[key] = [dict(row) for row in await cursor.fetchall()]
    return result


# ---- requests ----

Filter = Annotated[str, Query(max_length=200)]


@router.get("/requests")
async def list_requests(
    db: Reader,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    before_id: Annotated[
        Annotated[int, Field(ge=1, le=2**63 - 1)] | None, BeforeValidator(lambda v: v or None)
    ] = None,
    status: Literal["", "success", "error", "cancelled", "rejected"] = "",
    provider: Filter = "",
    model: Filter = "",
    client: Filter = "",
):
    """The request log, newest first. Pass next_before_id as before_id for the next page."""
    filters = [
        ("id < ?", before_id),
        ("status = ?", status),
        ("provider = ?", provider),
        ("? IN (model, provider_model)", model),
        ("caller_name = ?", client),
    ]
    used = [(sql, value) for sql, value in filters if value]
    where = " AND ".join(sql for sql, _ in used) or "1"
    cursor = await db.execute(
        f"SELECT * FROM request_log WHERE {where} ORDER BY id DESC LIMIT ?",
        [*(value for _, value in used), limit + 1],
    )
    rows = [{**dict(row), "stream": bool(row["stream"])} for row in await cursor.fetchall()]
    more = len(rows) > limit
    rows = rows[:limit]
    return {"requests": rows, "next_before_id": rows[-1]["id"] if more else None}


# ---- prices ----

PerMillionTokens = Annotated[
    float,
    Field(ge=0, le=1_000_000, allow_inf_nan=False),
    # A 422 repeats the bad value, and an infinite or NaN float cannot be sent as JSON.
    BeforeValidator(lambda v: str(v) if isinstance(v, float) else v),
]


class PriceBody(BaseModel):
    provider: Annotated[
        str, StringConstraints(to_lower=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
    ]
    model: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ]
    input_per_mtok: PerMillionTokens
    output_per_mtok: PerMillionTokens
    # For the provider's own prompt cache. Null: those tokens cost the same as other input.
    cached_input_per_mtok: PerMillionTokens | None = None
    cache_write_per_mtok: PerMillionTokens | None = None


@router.get("/prices")
async def list_prices():
    """USD per million tokens. A model that is not listed has an unknown cost."""
    return {"prices": await pricing.list_prices()}


@router.put("/prices")
async def put_price(body: PriceBody):
    """Add or change a price. It applies to new requests, not to ones already logged."""
    await pricing.set_price(**body.model_dump())
    return body


@router.delete("/prices")
async def delete_price(provider: str, model: str):
    if not await pricing.delete_price(provider.lower(), model):
        raise HTTPException(status_code=404, detail="No price for that provider and model")
    return {"message": "Price deleted"}
