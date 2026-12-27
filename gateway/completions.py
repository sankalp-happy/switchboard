"""
The path every chat request takes, whatever API shape it arrived in:

    prepare ─► limits ─► cache ─► router ─► cache store ─► request log

`complete()` runs it. An endpoint only translates its own wire format to and from a
ChatCompletionRequest, and turns the Completion it gets back into an HTTP response.
"""

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator

import anyio
import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from cache.redis_client import RedisCache
from core import request_log
from core.metrics import CACHE_HITS, CACHE_MISSES
from core.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    RequestRecord,
    RouteTrace,
)
from gateway import limits
from gateway.auth import Caller, require_client
from gateway.errors import GatewayError
from providers.base import UnsupportedParameterError
from routing.router import Router

logger = logging.getLogger("switchboard.gateway")

router = Router()
cache = RedisCache()
completions_router = APIRouter()


class RequestLog:
    """Collects what the request log needs and writes it once, however the request ends."""

    def __init__(self, request: ChatCompletionRequest, caller: Caller, endpoint: str,
                 request_id: str | None):
        self.start = time.perf_counter()
        self.created_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        # Callers may choose the id, but it ends up in logs and a response header.
        valid = re.fullmatch(r"[A-Za-z0-9._-]{1,64}", request_id or "")
        self.request_id = request_id if valid else uuid.uuid4().hex
        self.caller = caller
        self.endpoint = endpoint
        self.model = request.model  # before aliases are resolved
        self.stream = bool(request.stream)
        self.trace = RouteTrace()
        self.cache = "MISS"
        self.status = "cancelled"  # what is left if the client goes away
        self.http_status = 200
        self.error: str | None = None
        self.ttft_ms: float | None = None
        self._written = False

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self.start) * 1000

    def fail(self, error: Exception, http_status: int, status: str = "error") -> None:
        self.status, self.http_status = status, http_status
        self.error = (str(error) or repr(error))[:500]

    async def write(self) -> None:
        if self._written:
            return
        self._written = True
        usage = self.trace.usage
        prompt = usage.get("prompt_tokens") or 0
        completion = usage.get("completion_tokens") or 0
        if self.cache != "HIT":
            limits.settle(self.caller, prompt + completion)
        # Shielded: when a client disconnects this runs inside a scope that is already
        # cancelled, where any other await would be interrupted.
        with anyio.CancelScope(shield=True):
            await request_log.record(RequestRecord(
                created_at=self.created_at.replace("+00:00", "Z"),
                request_id=self.request_id,
                endpoint=self.endpoint,
                caller_id=self.caller.id,
                caller_name=self.caller.name,
                client_key_id=self.caller.client_key_id,
                model=self.model,
                provider=self.trace.provider,
                provider_model=self.trace.provider_model,
                key_id=self.trace.key_id,
                status=self.status,
                http_status=self.http_status,
                stream=self.stream,
                cache=self.cache,
                prompt_tokens=prompt,
                completion_tokens=completion,
                latency_ms=self.elapsed_ms(),
                ttft_ms=self.ttft_ms,
                attempts=self.trace.attempts,
                error=self.error,
            ))


class ChunkStream:
    """
    The chunks of a streamed answer. Iterating raises if the provider fails part-way.
    `aclose()` must be called however the response ends: it closes the upstream request
    and writes the request log.
    """

    def __init__(self, first: dict, chunks, log: RequestLog):
        self._first, self._chunks, self._log = first, chunks, log

    async def __aiter__(self) -> AsyncIterator[dict]:
        try:
            yield self._first
            async for chunk in self._chunks:
                yield chunk
            self._log.status = "success"
        except Exception as e:
            self._log.fail(e, 200)
            raise

    async def aclose(self) -> None:
        try:
            await self._chunks.aclose()
        finally:
            await self._log.write()


@dataclass
class Completion:
    """What complete() returns: `response`, or `stream` if the caller asked for one."""
    headers: dict[str, str] = field(default_factory=dict)
    response: ChatCompletionResponse | None = None
    stream: ChunkStream | None = None


async def complete(
    request: ChatCompletionRequest, caller: Caller, http_request: Request, endpoint: str
) -> Completion:
    """Answer a chat request, or raise GatewayError. See the module docstring."""
    log = RequestLog(request, caller, endpoint, http_request.headers.get("x-request-id"))
    result = None
    try:
        result = await _complete(request, caller, http_request, log)
        if result.response:
            log.status = "success"
        result.headers["X-Request-ID"] = log.request_id
        return result
    except Exception as e:
        error = _as_gateway_error(e)
        if error.status != 499:
            log.fail(error, error.status, "error" if error.status >= 500 else "rejected")
        else:
            log.http_status = 499
        error.headers["X-Request-ID"] = log.request_id
        raise error from e
    finally:
        if not (result and result.stream):  # a stream writes its log when it closes
            await log.write()


def _as_gateway_error(e: Exception) -> GatewayError:
    if isinstance(e, GatewayError):
        return e
    if isinstance(e, UnsupportedParameterError):
        return GatewayError(400, str(e), "unsupported_parameter", param=e.param)
    if isinstance(e, httpx.HTTPStatusError):
        # Only a 4xx gets here, and only if no other key or target could answer.
        return GatewayError.from_upstream(e.response)
    logger.error("Provider request failed: %s", e)
    return GatewayError(502, f"Bad Gateway: {e}", "upstream_error")


async def _complete(
    request: ChatCompletionRequest, caller: Caller, http_request: Request, log: RequestLog
) -> Completion:
    # Settles which provider and model are meant, so that two spellings of the same
    # request are the same request to the limits and the cache.
    await router.prepare(request)
    await limits.check(caller, request)

    # Streams bypass the cache.
    similarity = -1.0
    if not request.stream:
        try:
            cached, similarity = await cache.get_cached_response(request)
            if cached:
                CACHE_HITS.inc()
                log.cache = "HIT"
                log.trace.usage = cached.usage.model_dump()
                if request.provider:  # not an alias, so this is what the hit saved us from
                    log.trace.provider, log.trace.provider_model = request.provider, request.model
                return Completion(response=cached, headers={
                    "X-Cache": "HIT", "X-Semantic-Similarity": f"{similarity:.4f}",
                })
        except Exception as e:
            logger.warning("Failed to fetch from cache: %s", e)
    CACHE_MISSES.inc()

    if request.stream:
        chunks = router.stream_request(request, log.trace)
        first = await _first_chunk(chunks, http_request)
        log.ttft_ms = log.elapsed_ms()
        return Completion(
            stream=ChunkStream(first, chunks, log),
            headers={"X-Cache": "MISS", "X-Provider": log.trace.provider or ""},
        )

    result = await router.route_request(request, log.trace)
    try:
        await cache.set_cached_response(request, result.response)
    except Exception as e:
        logger.warning("Failed to write to cache: %s", e)

    headers = {
        "X-Cache": "MISS",
        "X-Provider": result.provider,
        "X-Latency-Ms": f"{result.latency_ms:.1f}",
    }
    if similarity > -1.0:
        headers["X-Semantic-Similarity"] = f"{similarity:.4f}"
    return Completion(response=result.response, headers=headers)


async def _first_chunk(chunks, http_request: Request) -> dict:
    """
    Wait for the first chunk, trying other keys as needed. Raises a 499, with the upstream
    request closed, if the client disconnects first; nothing else notices that, because
    the response has not started.
    """
    async def client_gone():
        while (await http_request.receive())["type"] != "http.disconnect":
            pass

    opening = asyncio.ensure_future(anext(chunks))
    gone = asyncio.create_task(client_gone())
    try:
        await asyncio.wait({opening, gone}, return_when=asyncio.FIRST_COMPLETED)
        if opening.done():
            return opening.result()
        raise GatewayError(499, "Client closed the request", "client_closed")
    finally:
        gone.cancel()
        if not opening.done():
            opening.cancel()
            await asyncio.wait({opening})


class EventStreamResponse(StreamingResponse):
    """
    Sends `body` (already formatted server-sent events) and closes the completion's stream
    however the response ends. Starlette does not do that when the client disconnects.
    """

    def __init__(self, body: AsyncIterator[str], completion: Completion):
        super().__init__(body, media_type="text/event-stream", headers={
            **completion.headers,
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # stops nginx holding chunks back
        })
        self._stream = completion.stream

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._stream.aclose()


# ---- OpenAI endpoint ------------------------------------------------------

def _sse(data: dict) -> str:
    return f"data: {json.dumps(data)}\n\n"


async def _openai_events(chunks: ChunkStream) -> AsyncIterator[str]:
    """
    A failure after the first chunk can no longer change the HTTP status, so it becomes an
    `error` event, which OpenAI clients raise. It is never followed by [DONE]: a reply that
    was cut off must not look like one that finished.
    """
    try:
        async for chunk in chunks:
            yield _sse(chunk)
        yield "data: [DONE]\n\n"
    except Exception as e:
        logger.error("Provider stream failed after it started: %r", e)
        message = f"The provider's stream failed before it finished: {str(e) or repr(e)}"
        yield _sse({"error": {"message": message, "type": "upstream_error"}})


@completions_router.post("/v1/chat/completions", response_model=ChatCompletionResponse)
async def chat_completions(
    request: ChatCompletionRequest,
    http_request: Request,
    caller: Caller = Depends(require_client),
) -> Response:
    result = await complete(request, caller, http_request, "/v1/chat/completions")
    if result.stream:
        return EventStreamResponse(_openai_events(result.stream), result)
    # exclude_unset: callers append the returned message to their next request, and some
    # providers reject keys that are null only because we declared them.
    body = result.response.model_dump(mode="json", exclude_unset=True)
    return JSONResponse(body, headers=result.headers)
