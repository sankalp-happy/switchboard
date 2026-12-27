"""
Response cache in Redis. Every key hashes the caller's id, so no caller can be answered
from another's entries.

    entry:<hash>  one answer. The hash covers caller, scope and all messages, so finding an
                  identical request is a single GET and needs no embedding.
    index:<hash>  sorted set of the questions asked in one context, scored by expiry. The
                  hash covers caller, scope, every message but the last, and the numbers in
                  the last. Each member is an entry's hash followed by the question's vector.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Optional

import numpy as np
import redis.asyncio as redis
from google import genai

from core.config import settings
from core.schemas import ChatCompletionRequest, ChatCompletionResponse

logger = logging.getLogger("switchboard.cache")

PREFIX = "switchboard:cache:"
ENTRY, INDEX = PREFIX + "entry:", PREFIX + "index:"
EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIMENSIONS = 768
EMBEDDING_TIMEOUT_SECONDS = 5
# ponytail: an index is read whole, so this bounds one lookup to about 800 KB. A context
# with more live questions than this forgets the oldest; use Redis vector search then.
MAX_INDEX_ENTRIES = 256
REDIS_RETRY_SECONDS = 5
EMBEDDING_RETRY_SECONDS = 30
DIGEST_BYTES = hashlib.sha256().digest_size


class CacheUnavailable(Exception):
    """Redis cannot be reached. Already logged."""


@dataclass
class CacheSlot:
    """Where one request's answer belongs. The lookup leaves the vector for the store."""
    digest: bytes
    index_key: str
    question: Optional[str]  # None: only an identical request may match
    vector: Optional[np.ndarray] = None
    similarity: Optional[float] = None  # the best seen; None if nothing was compared

    @property
    def entry_key(self) -> str:
        return ENTRY + self.digest.hex()


@dataclass
class CacheHit:
    response: ChatCompletionResponse
    provider: Optional[str]
    provider_model: Optional[str]
    type: str = "exact"  # or "semantic"


def _digest(*parts: Any) -> bytes:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).digest()


class RedisCache:
    def __init__(self):
        # Bytes, not text: the index holds raw vectors. The timeouts bound what a dead
        # Redis can add to a request.
        self.redis_client = redis.from_url(
            settings.REDIS_URL, socket_connect_timeout=0.5, socket_timeout=1
        )
        self.ttl = settings.CACHE_TTL_SECONDS
        self.similarity_threshold = settings.CACHE_SIMILARITY_THRESHOLD
        self._redis_down_until = 0.0
        self._embedding_down_until = 0.0

        # genai.Client() raises without a key, and this runs at import time.
        if settings.GOOGLE_API_KEY:
            self.genai_client = genai.Client(api_key=settings.GOOGLE_API_KEY)
        else:
            self.genai_client = None
            logger.warning("GOOGLE_API_KEY is not set; only identical requests hit the cache.")

    @contextmanager
    def _redis(self):
        """Wrap every use of Redis: after a failure, the next few seconds fail at once."""
        if time.monotonic() < self._redis_down_until:
            raise CacheUnavailable("Redis is unavailable")
        try:
            yield self.redis_client
        except (redis.ConnectionError, redis.TimeoutError, OSError) as e:
            self._redis_down_until = time.monotonic() + REDIS_RETRY_SECONDS
            logger.error("Redis unreachable (%s): %s. Serving requests without the cache. "
                         "Check REDIS_PASSWORD and REDIS_URL.", type(e).__name__, e)
            raise CacheUnavailable("Redis is unavailable") from e

    async def _get_embedding(self, text: str) -> Optional[np.ndarray]:
        """A unit vector for the text, or None to do without the semantic tier."""
        if self.genai_client is None or time.monotonic() < self._embedding_down_until:
            return None
        try:
            async with asyncio.timeout(EMBEDDING_TIMEOUT_SECONDS):
                result = await self.genai_client.aio.models.embed_content(
                    model=EMBEDDING_MODEL,
                    contents=text,
                    config={"output_dimensionality": EMBEDDING_DIMENSIONS},
                )
            vector = np.array(result.embeddings[0].values, dtype="<f4")
            norm = np.linalg.norm(vector)
            return vector / norm if norm else None
        except Exception as e:
            if isinstance(e, TimeoutError):  # do not make every miss wait this long
                self._embedding_down_until = time.monotonic() + EMBEDDING_RETRY_SECONDS
            # Not the message: it comes from a service that was just sent the prompt.
            logger.error("Embedding failed: %s %s", type(e).__name__, getattr(e, "code", ""))
            return None

    def _scope(self, request: ChatCompletionRequest) -> Dict[str, Any]:
        """
        Everything besides the messages that can change the output. A cached entry
        only answers a request whose scope is identical: model, provider, and every
        parameter the caller set. Parameters are not listed by name, so a new one is
        never ignored by accident. The gateway resolves the default provider first.
        """
        return request.model_dump(
            mode="json", exclude={"messages", "stream", "stream_options"},
            exclude_unset=True, exclude_none=True,
        )

    def slot(
        self, request: ChatCompletionRequest, caller_id: str, route: Optional[dict] = None
    ) -> Optional[CacheSlot]:
        """
        None if the request must bypass the cache: a tool call depends on state outside the
        prompt, and so can a content part (an image URL). Call this before routing, which
        may rewrite the request.
        """
        if self.ttl <= 0 or not request.messages:
            return None
        if request.tools or request.model_extra.get("functions"):
            return None
        if any(m.role == "tool" or m.tool_calls or not isinstance(m.content, str)
               for m in request.messages):
            return None

        # With the route, so that changing an alias's targets retires its old answers.
        scope = [self._scope(request), route]
        *history, last = [m.model_dump(mode="json") for m in request.messages]
        question = last["content"]
        # "17 * 23" and "17 * 24" embed almost alike, so numbers have to match exactly.
        numbers = re.findall(r"-?\d+(?:[.,:/]\d+)*", question)
        index = _digest(caller_id, scope, history, {**last, "content": numbers},
                        EMBEDDING_MODEL, EMBEDDING_DIMENSIONS)
        return CacheSlot(
            digest=_digest(caller_id, scope, [*history, last]),
            index_key=INDEX + index.hex(),
            question=question if last["role"] == "user" and question.strip() else None,
        )

    async def get_cached_response(self, slot: CacheSlot) -> Optional[CacheHit]:
        """Raises CacheUnavailable if Redis could not be asked."""
        with self._redis() as client:
            hit = self._parse(await client.get(slot.entry_key))
        if hit or not slot.question:
            return hit

        slot.vector = await self._get_embedding(slot.question)
        if slot.vector is None:
            slot.question = None  # do not try again when storing
            return None
        with self._redis() as client:
            async with client.pipeline() as pipe:
                pipe.zremrangebyscore(slot.index_key, "-inf", time.time())
                pipe.zrange(slot.index_key, 0, -1)
                _, members = await pipe.execute()
            if not members:
                return None
            vectors = np.frombuffer(b"".join(m[DIGEST_BYTES:] for m in members), dtype="<f4")
            similarities = vectors.reshape(len(members), -1) @ slot.vector
            best = int(similarities.argmax())
            slot.similarity = float(similarities[best])
            if slot.similarity < self.similarity_threshold:
                return None
            hit = self._parse(await client.get(ENTRY + members[best][:DIGEST_BYTES].hex()))
            if hit is None:  # Redis evicted the entry before it expired
                await client.zrem(slot.index_key, members[best])
                return None
        hit.type = "semantic"
        return hit

    @staticmethod
    def _parse(raw: Optional[bytes]) -> Optional[CacheHit]:
        if raw is None:
            return None
        try:
            entry = json.loads(raw)
            return CacheHit(ChatCompletionResponse(**entry["response"]),
                            entry["provider"], entry["provider_model"])
        except (ValueError, TypeError, KeyError) as e:
            logger.warning("Ignoring an unreadable cache entry: %s", type(e).__name__)
            return None

    async def set_cached_response(
        self, slot: CacheSlot, response: ChatCompletionResponse,
        provider: Optional[str], provider_model: Optional[str],
    ) -> None:
        """Store a finished text answer; anything else is ignored."""
        if not response.choices or any(
            c.finish_reason != "stop" or c.message.tool_calls for c in response.choices
        ):
            return
        entry = json.dumps({
            "response": response.model_dump(mode="json", exclude_unset=True),
            "provider": provider,
            "provider_model": provider_model,
        })
        with self._redis() as client:
            await client.setex(slot.entry_key, self.ttl, entry)
        if slot.vector is None and slot.question:  # the lookup was skipped
            slot.vector = await self._get_embedding(slot.question)
        if slot.vector is None:
            return
        with self._redis() as client:
            async with client.pipeline() as pipe:
                member = slot.digest + slot.vector.astype("<f4").tobytes()
                pipe.zadd(slot.index_key, {member: time.time() + self.ttl})
                pipe.zremrangebyrank(slot.index_key, 0, -MAX_INDEX_ENTRIES - 1)
                pipe.expire(slot.index_key, self.ttl)
                await pipe.execute()

    # ---- operations -------------------------------------------------------

    async def status(self) -> str:
        try:
            with self._redis() as client:
                await client.ping()
            return "ok"
        except Exception:
            return "unavailable"

    async def count(self) -> int:
        # ponytail: SCAN walks the whole Redis database; keep a counter if that gets slow.
        with self._redis() as client:
            return sum([1 async for _ in client.scan_iter(match=ENTRY + "*", count=1000)])

    async def clear(self) -> int:
        """Delete everything the cache stored. Returns how many answers that was."""
        async def delete(prefix: str) -> int:
            deleted, batch = 0, []
            async for key in client.scan_iter(match=prefix + "*", count=1000):
                batch.append(key)
                if len(batch) == 500:
                    deleted += await client.unlink(*batch)
                    batch = []
            return deleted + (await client.unlink(*batch) if batch else 0)

        with self._redis() as client:
            await delete(INDEX)
            return await delete(ENTRY)
