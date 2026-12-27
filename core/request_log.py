"""The request log: one row per /v1 request, never with prompt or response text."""

from core.database import get_db
from core.schemas import RequestRecord


async def record(entry: RequestRecord) -> None:
    """Store one finished request. Must never raise: the caller already has its answer."""


async def spend_usd(client_key_id: int, since: str) -> float:
    """What this client's requests have cost since `since`. Unpriced requests count as 0."""
    db = await get_db()
    cursor = await db.execute(
        "SELECT COALESCE(SUM(cost_usd), 0.0) FROM request_log "
        "WHERE client_key_id = ? AND created_at >= ?",
        (client_key_id, since),
    )
    return (await cursor.fetchone())[0]
