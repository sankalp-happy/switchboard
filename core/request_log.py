"""The request log: one row per /v1 request, never with prompt or response text."""

from core.schemas import RequestRecord


async def record(entry: RequestRecord) -> None:
    """Store one finished request. Must never raise: the caller already has its answer."""
