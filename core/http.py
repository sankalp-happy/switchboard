"""One pooled HTTP client for all provider calls, so a request rarely needs a new TLS handshake."""

import asyncio
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

# The read timeout is the longest silence allowed, not a limit on the whole request.
# Without streaming, though, a completion is silent until it is finished, so this has
# to be long enough to generate a few thousand tokens.
TIMEOUT = httpx.Timeout(30.0, read=120.0)

_client: httpx.AsyncClient | None = None
_loop: asyncio.AbstractEventLoop | None = None


def client() -> httpx.AsyncClient:
    """The shared client. Do not close it: close the responses you open with it."""
    global _client, _loop
    loop = asyncio.get_running_loop()
    # Pooled connections belong to the event loop they were opened on.
    if _client is None or _client.is_closed or _loop is not loop:
        _client = httpx.AsyncClient(
            timeout=TIMEOUT,
            # No cap on open connections: long streams would use it up and block the rest.
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=100,
                                keepalive_expiry=30.0),
            # Refuse cookies. One set for one API key must not be sent with another.
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        )
        _loop = loop
    return _client


async def close() -> None:
    if _client is not None:
        await _client.aclose()
