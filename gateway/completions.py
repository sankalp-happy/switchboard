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
from typing import Any, AsyncIterator, Callable

import anyio
import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from cache.redis_client import CacheHit, CacheSlot, CacheUnavailable, RedisCache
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
from gateway.errors import GatewayError, OpenAIRoute
from providers.base import UnsupportedParameterError
from routing.router import Router

logger = logging.getLogger("switchboard.gateway")

router = Router()
cache = RedisCache()
completions_router = APIRouter(route_class=OpenAIRoute)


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
        self.cache = "BYPASS"  # until the cache has been asked
        self.status = "cancelled"  # what is left if the client goes away
        self.http_status = 200
        self.error: str | None = None
        self.ttft_ms: float | None = None
        self.held = None  # what limits.check set aside for this request
        self.received_bytes = 0  # of a stream's text, whatever part of the answer it is
        self._request = request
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
        try:
            await self._write()
        finally:
            # Last, so that at no moment is the request in neither sum. And whatever happens, or
            # the caller would be refused until the gateway restarts.
            limits.release(self.caller, self.held)

    async def _write(self) -> None:
        usage = self.trace.usage
        # int(): a stream's usage is whatever the provider sent.
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        estimated = False
        cut_off = self.status != "success"
        started = self.ttft_ms is not None  # a stream, with at least one chunk
        if started and self.cache != "HIT" and (cut_off or not (prompt and completion)):
            # The final usage comes last in a stream. Without this, hanging up before it would
            # be a way to read answers that no budget or limit ever counts.
            estimated = True
            prompt = prompt or limits.prompt_estimate(self._request)
            if cut_off or not completion:
                completion = max(completion, limits.estimate_tokens(self.received_bytes))
        details = usage.get("prompt_tokens_details")
        details = details if isinstance(details, dict) else {}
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
                cached_tokens=int(details.get("cached_tokens") or 0),
                cache_write_tokens=int(details.get("cache_write_tokens") or 0),
                completion_tokens=completion,
                usage_estimated=estimated,
                latency_ms=self.elapsed_ms(),
                ttft_ms=self.ttft_ms,
                attempts=self.trace.attempts,
                error=self.error,
            ))


class ChunkStream:
    """
    The chunks of a streamed answer. Iterating raises if the provider fails part-way.
    `aclose()` must be called however the response ends: it closes the upstream request
    and writes the request log. If every chunk was delivered, it then passes the whole
    answer to `store`.
    """

    def __init__(self, first: dict, chunks, log: RequestLog, store=None):
        self._first, self._chunks, self._log, self._store = first, chunks, log, store
        self._answer = _StreamedAnswer()

    async def __aiter__(self) -> AsyncIterator[dict]:
        try:
            self._add(self._first)
            yield self._first
            async for chunk in self._chunks:
                self._add(chunk)
                yield chunk
            self._log.status = "success"
        except Exception as e:
            self._log.fail(e, 200)
            raise

    def _add(self, chunk: dict) -> None:
        self._answer.add(chunk)
        self._log.received_bytes += _text_bytes((chunk.get("native") or {}).get("delta")) + sum(
            _text_bytes(choice.get("delta")) for choice in chunk.get("choices") or ()
        )

    async def aclose(self) -> None:
        try:
            await self._chunks.aclose()
        finally:
            await self._log.write()
        store, self._store = self._store, None
        if store and self._log.status == "success" and self._answer.complete:
            # Clients hang up once they have read [DONE]; see RequestLog.write.
            with anyio.CancelScope(shield=True):
                try:
                    await store(self._answer.response(self._log.trace.usage))
                except Exception as e:  # say, usage in a shape only the client understands
                    logger.warning("Could not cache a streamed answer: %s", type(e).__name__)


def _text_bytes(value) -> int:
    """All the text in a delta: content, reasoning, and the arguments of tool calls."""
    if isinstance(value, str):
        return len(value.encode("utf-8", "replace"))
    if isinstance(value, dict):
        skip = ("role", "type", "id", "signature")
        return sum(_text_bytes(v) for k, v in value.items() if k not in skip)
    return sum(map(_text_bytes, value)) if isinstance(value, list) else 0


class _StreamedAnswer:
    """
    Joins a stream into the response it would have been. `complete` stays False if that
    would lose anything: only one choice of plain text can be put together again.
    """
    # Besides the text, these are all a chunk may hold. The last two mean nothing once the
    # stream is over.
    CHUNK_FIELDS = {"id", "object", "created", "model", "choices", "usage",
                    "system_fingerprint", "service_tier", "x_groq", "obfuscation"}

    def __init__(self):
        self._first: dict = {}
        self._text: list[str] = []
        self._finish_reason = None
        self._faithful = True

    @property
    def complete(self) -> bool:
        return self._faithful and self._finish_reason == "stop"

    def add(self, chunk: dict) -> None:
        if not self._faithful:
            return
        self._first = self._first or chunk
        choices = chunk.get("choices") or []
        self._faithful = len(choices) < 2 and self._only(chunk, self.CHUNK_FIELDS)
        for choice in choices:
            delta = choice.get("delta") or {}
            text = delta.get("content")
            self._faithful = (
                self._faithful
                and not choice.get("index")
                and self._only(choice, {"index", "delta", "finish_reason"})
                and self._only(delta, {"role", "content"})
                and isinstance(text, str | None)
            )
            self._text.append(text or "")
            self._finish_reason = choice.get("finish_reason") or self._finish_reason

    @staticmethod
    def _only(data: dict, fields: set) -> bool:
        return not any(value for key, value in data.items() if key not in fields)

    def response(self, usage: dict) -> ChatCompletionResponse:
        first = self._first
        extra = {k: first[k] for k in ("system_fingerprint", "service_tier") if first.get(k)}
        return ChatCompletionResponse(
            id=first.get("id") or f"chatcmpl-{uuid.uuid4().hex}",
            created=first.get("created") or int(time.time()),
            model=first.get("model") or "",
            choices=[{
                "index": 0,
                "message": {"role": "assistant", "content": "".join(self._text)},
                "finish_reason": self._finish_reason,
            }],
            usage=usage,
            **extra,
        )


async def _replay(response: ChatCompletionResponse, include_usage: bool) -> AsyncIterator[dict]:
    """A cached answer as the chunks of a stream."""
    data = response.model_dump(mode="json", exclude_unset=True)
    choices, usage = data.pop("choices"), data.pop("usage")
    base = {**data, "object": "chat.completion.chunk"}

    def chunk(choice: dict, delta: dict, finish_reason=None, **extra) -> dict:
        return {**base, "choices": [{"index": choice["index"], "delta": delta,
                                     "finish_reason": finish_reason, **extra}]}

    for choice in choices:
        message = dict(choice.pop("message"))
        finish_reason = choice.pop("finish_reason")
        yield chunk(choice, {"role": message.pop("role"), "content": ""})
        # What is left of the choice, such as logprobs, belongs to its text.
        yield chunk(choice, message, **{k: v for k, v in choice.items() if k != "index"})
        yield chunk(choice, {}, finish_reason)
    if include_usage and usage:
        yield {**base, "choices": [], "usage": usage}


@dataclass
class Completion:
    """What complete() returns: `response`, or `stream` if the caller asked for one."""
    headers: dict[str, str] = field(default_factory=dict)
    response: ChatCompletionResponse | None = None
    stream: ChunkStream | None = None
    body: Any = None  # `response` as complete()'s `render` made it


async def complete(
    request: ChatCompletionRequest, caller: Caller, http_request: Request, endpoint: str,
    call: Callable[..., AsyncIterator[Any]] | None = None,
    render: Callable[[ChatCompletionResponse], Any] | None = None,
) -> Completion:
    """
    Answer a chat request, or raise GatewayError. See the module docstring.

    `call` stands in for Router.generate or Router.stream, as in Router.route_request. What it
    makes of provider 'anthropic' is never cached: see gateway/messages.py. `render` translates
    a response for the endpoint; done here, so that an answer it cannot use is logged as failed.
    """
    log = RequestLog(request, caller, endpoint, http_request.headers.get("x-request-id"))
    result = None
    try:
        result = await _complete(request, caller, http_request, log, call)
        if result.response:
            result.body = render(result.response) if render else None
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
    return GatewayError(502, f"Bad Gateway: {request_log.redact(str(e))}", "upstream_error")


async def _complete(
    request: ChatCompletionRequest, caller: Caller, http_request: Request, log: RequestLog,
    call: Callable[..., AsyncIterator[Any]] | None,
) -> Completion:
    # Settles which provider and model are meant, so that two spellings of the same
    # request are the same request to the limits and the cache.
    route = await router.prepare(request)
    log.held = await limits.check(caller, request, route)

    # Taken now because routing may rewrite the request. None: it cannot be cached.
    slot = cache.slot(request, caller.id, route)
    targets = route["targets"] if route else [{"provider": request.provider}]
    if call and any(target["provider"] == "anthropic" for target in targets):
        slot = None
    cache_control = ",".join(http_request.headers.getlist("cache-control")).lower()
    directives = {d.strip() for d in cache_control.split(",")}
    if "no-store" in directives:
        slot = None
    hit = None
    if slot and "no-cache" not in directives:
        try:
            hit = await cache.get_cached_response(slot)
            log.cache = "HIT" if hit else "MISS"
            (CACHE_HITS if hit else CACHE_MISSES).inc()
        except CacheUnavailable:
            pass
        except Exception as e:
            logger.warning("Failed to fetch from cache: %s", e)
    if hit:
        return await _from_cache(hit, request, slot, log)

    async def store(response: ChatCompletionResponse) -> None:
        if not slot:
            return
        try:
            await cache.set_cached_response(
                slot, response, log.trace.provider, log.trace.provider_model
            )
        except CacheUnavailable:
            pass
        except Exception as e:
            logger.warning("Failed to write to cache: %s", e)

    headers = {"X-Cache": log.cache}
    if slot and slot.similarity is not None:
        headers["X-Semantic-Similarity"] = f"{slot.similarity:.4f}"

    if request.stream:
        chunks = router.stream_request(request, log.trace, call)
        first = await _first_chunk(chunks, http_request)
        log.ttft_ms = log.elapsed_ms()
        headers["X-Provider"] = log.trace.provider or ""
        return Completion(stream=ChunkStream(first, chunks, log, store), headers=headers)

    result = await router.route_request(request, log.trace, call)
    await store(result.response)
    headers["X-Provider"] = result.provider
    headers["X-Latency-Ms"] = f"{result.latency_ms:.1f}"
    return Completion(response=result.response, headers=headers)


async def _from_cache(
    hit: CacheHit, request: ChatCompletionRequest, slot: CacheSlot, log: RequestLog
) -> Completion:
    # Who answered first, so that what the hit saved can be priced.
    log.trace.provider, log.trace.provider_model = hit.provider, hit.provider_model
    log.trace.usage = hit.response.usage.model_dump()
    headers = {"X-Cache": "HIT", "X-Cache-Type": hit.type}
    if hit.type == "semantic":
        headers["X-Semantic-Similarity"] = f"{slot.similarity:.4f}"
    if not request.stream:
        return Completion(response=hit.response, headers=headers)
    chunks = _replay(hit.response, bool((request.stream_options or {}).get("include_usage")))
    first = await anext(chunks)
    log.ttft_ms = log.elapsed_ms()
    return Completion(stream=ChunkStream(first, chunks, log), headers=headers)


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
        reason = request_log.redact(str(e) or repr(e))
        message = f"The provider's stream failed before it finished: {reason}"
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
