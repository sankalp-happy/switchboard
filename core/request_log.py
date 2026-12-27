"""The request log: one row per request that reached the pipeline, never with prompt or response text."""

import logging
import re
from datetime import datetime, timedelta, timezone

from core import pricing
from core.config import settings
from core.database import get_db
from core.metrics import COST_USD, REQUESTS, TIME_TO_FIRST_TOKEN
from core.schemas import RequestRecord

logger = logging.getLogger("switchboard.request_log")

# Upstream errors can quote the key they refused. Prefixed keys have no minimum length,
# because the text was truncated before it got here and may end in the middle of one.
_SECRETS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"\bbearer\s+[^\s\"',}]+",
        r"\b(?:sk|gsk|pk|rk|sb|hf|xai|nvapi|csk|fw|tgp|pplx|r8)[-_][\w*.+/=-]+",
        r"\b(?:AIza|AQ\.|eyJ)[\w*.+/=-]+",
        r"(?<![a-z])(?:api[ _-]?key|key|token|secret|password|authorization)(?: provided)?"
        r"[\"']?\s*[:=]\s*[\"']?[^\s\"',&}]+",
        # Keys of custom providers can look like anything: any long run of letters and digits.
        r"\b(?=\w*\d)(?=\w*[a-z])\w{24,}",
    )
]
# Groq puts what the model wrote in this field.
_MODEL_OUTPUT = re.compile(r"failed_generation.*", re.IGNORECASE | re.DOTALL)


def redact(text: str) -> str:
    text = _MODEL_OUTPUT.sub("failed_generation [redacted]", text)
    for pattern in _SECRETS:
        text = pattern.sub("[redacted]", text)
    return text


async def record(entry: RequestRecord) -> None:
    """Store one finished request. Must never raise: the caller already has its answer."""
    try:
        hit = entry.cache == "HIT"
        price = await pricing.find(entry.provider, entry.provider_model)
        value = price.cost(
            entry.prompt_tokens, entry.completion_tokens,
            entry.cached_tokens, entry.cache_write_tokens,
        ) if price else None
        if hit:
            cost, saved = 0.0, value
        else:
            cost, saved = value, None
            if not entry.prompt_tokens and not entry.completion_tokens:
                # Refused requests are free. But if a provider was answering and usage never
                # arrived (the client left, or it is not reported), the cost is unknown.
                answered = entry.attempts and entry.http_status in (200, 499)
                cost = None if answered else 0.0

        REQUESTS.labels(endpoint=entry.endpoint, status=entry.status, cache=entry.cache).inc()
        if price and cost:
            COST_USD.labels(provider=entry.provider, model=price.model).inc(cost)
        if entry.ttft_ms is not None and entry.provider:
            TIME_TO_FIRST_TOKEN.labels(provider=entry.provider).observe(entry.ttft_ms / 1000)

        row = entry.model_dump() | {
            "cost_usd": cost,
            "saved_usd": saved,
            "model": entry.model[:200],  # whatever the caller sent, however long
            "provider_model": (entry.provider_model or "")[:200] or None,
            "error": redact(entry.error) if entry.error else None,
        }
        db = await get_db()
        # The names are RequestRecord's fields, never input.
        await db.execute(
            f"INSERT INTO request_log ({', '.join(row)}) "
            f"VALUES ({', '.join(':' + name for name in row)})",
            row,
        )
        await db.commit()
    except Exception as e:
        logger.warning("Could not write request %s to the log: %r", entry.request_id, e)


async def spend_usd(client_key_id: int, since: str) -> float:
    """What a client key has cost from `since` (a created_at value) until now."""
    db = await get_db()
    cursor = await db.execute(
        "SELECT COALESCE(SUM(cost_usd), 0.0) FROM request_log "
        "WHERE client_key_id = ? AND created_at >= ?",
        (client_key_id, since),
    )
    return (await cursor.fetchone())[0]


def timestamp(when: datetime) -> str:
    """The format of created_at, which sorts as text."""
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


DELETE_BATCH = 5000


async def delete_expired() -> int:
    """Delete rows past their retention. Returns rows deleted."""
    days = settings.REQUEST_LOG_RETENTION_DAYS
    if days < 1:
        return 0  # a zero must not wipe the log that budgets are summed from
    cutoff = timestamp(datetime.now(timezone.utc) - timedelta(days=days))
    db = await get_db()
    deleted = 0
    while True:
        # In batches, because every request waits for the same connection.
        cursor = await db.execute(
            "DELETE FROM request_log WHERE id IN "
            "(SELECT id FROM request_log WHERE created_at < ? LIMIT ?)",
            (cutoff, DELETE_BATCH),
        )
        await db.commit()
        deleted += cursor.rowcount
        if cursor.rowcount < DELETE_BATCH:
            return deleted
