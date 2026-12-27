"""
Router — simple key-availability-based routing.
No cost routing, no strategy matrix. Just:
  1. Pick the provider's key with most remaining quota
  2. Call the provider
  3. Update rate limits from response headers
  4. On 429 / exhaustion -> switch to next key and retry
"""

import logging
import time
from contextlib import aclosing
from functools import partial
from typing import AsyncIterator, Callable

import anyio
import httpx

from core.schemas import ChatCompletionRequest, ProviderResult, RouteTrace
from core.key_manager import key_manager
from core.database import list_custom_providers, record_usage
from core.config import settings
from core.metrics import (
    PROVIDER_REQUESTS,
    PROVIDER_LATENCY,
    KEY_SWITCHES,
    TOKENS_PROCESSED,
)
from providers.base import LLMProvider, UnsupportedParameterError
from providers.openai_compat import CustomProvider
from providers.groq_provider import GroqProvider
from providers.google_provider import GoogleProvider
from providers.anthropic_provider import AnthropicProvider

logger = logging.getLogger("switchboard.router")

# The rest come from the database; see POST /admin/providers.
BUILT_IN_PROVIDERS = {
    "groq": GroqProvider,
    "google": GoogleProvider,
    "anthropic": AnthropicProvider,
}


class Router:
    def __init__(self, provider_name: str | None = None):
        # Not checked here: it may be a custom provider, and the database is not open yet.
        self.provider_name = provider_name or settings.SWITCHBOARD_PROVIDER or "groq"

    async def resolve_provider(self, name: str) -> Callable[..., LLMProvider]:
        """What to call with `api_key=` to get this provider's adapter."""
        if name in BUILT_IN_PROVIDERS:
            return BUILT_IN_PROVIDERS[name]
        custom = await list_custom_providers()
        if name in custom:
            return partial(CustomProvider, name, custom[name])
        valid = ", ".join(sorted([*BUILT_IN_PROVIDERS, *custom]))
        raise ValueError(f"Unknown provider '{name}'. Valid providers: {valid}")

    async def prepare(self, request: ChatCompletionRequest) -> None:
        """Fill in what the caller left out, so equal requests look equal from here on."""
        request.provider = request.provider or self.provider_name

    async def route_request(
        self, request: ChatCompletionRequest, trace: RouteTrace | None = None
    ) -> ProviderResult:
        """
        Try available keys in order of remaining quota.
        Retry with the next key on 429 or rate-limit exhaustion.
        """
        trace = trace if trace is not None else RouteTrace()
        provider_name, adapter, keys = await self._select_keys(request)
        last_error = None

        for attempt, (api_key, key_id) in enumerate(keys):
            provider = self._provider(adapter, api_key, key_id, attempt)
            trace.provider, trace.provider_model = provider_name, request.model
            trace.key_id = key_id
            trace.attempts += 1
            try:
                result = await provider.generate(request)
                result.key_id = key_id
                trace.usage = result.response.usage.model_dump()

                # Update rate limits from response headers
                await key_manager.update_rate_limits(key_id, result.rate_limit_headers)
                await self._record(
                    provider_name, key_id, "success", result.latency_ms / 1000,
                    result.response.usage.model_dump(),
                )
                return result
            except Exception as e:
                last_error = e
                await self._handle_failure(provider_name, key_id, e)

        raise self._exhausted(provider_name, keys, last_error)

    async def stream_request(
        self, request: ChatCompletionRequest, trace: RouteTrace | None = None
    ) -> AsyncIterator[dict]:
        """
        Like route_request, but yields OpenAI chunks as the provider produces them.

        Keys fail over only until the first chunk is yielded. After that the client holds
        part of an answer, so any failure is raised, including a stream that just stops
        without a finish reason. Closing this generator closes the upstream request.
        """
        trace = trace if trace is not None else RouteTrace()
        provider_name, adapter, keys = await self._select_keys(request)
        wants_usage = (request.stream_options or {}).get("include_usage")
        last_error = None

        for attempt, (api_key, key_id) in enumerate(keys):
            provider = self._provider(adapter, api_key, key_id, attempt)
            trace.provider, trace.provider_model = provider_name, request.model
            trace.key_id = key_id
            trace.attempts += 1
            start = time.time()
            started = False
            usage: dict = {}
            unfinished = set(range(request.n or 1))
            status = "cancelled"  # what is left if the client goes away
            try:
                async with aclosing(provider.stream(request)) as chunks:
                    async for chunk in chunks:
                        usage = trace.usage = chunk.pop("usage", None) or usage
                        if not chunk.get("choices"):
                            continue
                        for choice in chunk["choices"]:
                            if choice.get("finish_reason"):
                                unfinished.discard(choice.get("index", 0))
                        if not started:
                            await key_manager.update_rate_limits(
                                key_id, provider.stream_rate_limits
                            )
                            started = True
                        yield chunk

                if unfinished:
                    raise RuntimeError("Provider stream ended without a finish reason")
                status = "success"
                if wants_usage and usage:
                    yield {**chunk, "choices": [], "usage": usage}
                return
            except Exception as e:
                if started:
                    status = "error"
                    raise
                status = None  # _handle_failure counts it
                last_error = e
                await self._handle_failure(provider_name, key_id, e)
            finally:
                if status:
                    await self._record(provider_name, key_id, status, time.time() - start, usage)

        raise self._exhausted(provider_name, keys, last_error)

    async def _select_keys(
        self, request: ChatCompletionRequest
    ) -> tuple[str, Callable[..., LLMProvider], list]:
        """This request's provider, its adapter, and its enabled keys in the order to try them."""
        provider_name = request.provider or self.provider_name
        adapter = await self.resolve_provider(provider_name)

        try:
            best = await key_manager.get_available_key(provider_name)
            all_keys = await key_manager.get_all_keys(provider_name)
        except RuntimeError as e:
            raise Exception(str(e)) from e

        # Best key first, then every other enabled key exactly once.
        return provider_name, adapter, [best] + [key for key in all_keys if key[1] != best[1]]

    @staticmethod
    def _provider(
        adapter: Callable[..., LLMProvider], api_key: str, key_id: int, attempt: int
    ) -> LLMProvider:
        if attempt > 0:
            KEY_SWITCHES.inc()
            logger.info(f"Switched to key id={key_id} (attempt {attempt + 1})")
        return adapter(api_key=api_key)

    async def _record(
        self, provider_name: str, key_id: int, status: str, latency: float, usage: dict
    ) -> None:
        """Metrics and per-key usage for a request the provider accepted."""
        prompt_tokens = usage.get("prompt_tokens") or 0
        completion_tokens = usage.get("completion_tokens") or 0

        self._count(provider_name, key_id, status)
        if status == "success":
            PROVIDER_LATENCY.labels(provider=provider_name).observe(latency)
        TOKENS_PROCESSED.labels(
            provider=provider_name, key_label=str(key_id), direction="input"
        ).inc(prompt_tokens)
        TOKENS_PROCESSED.labels(
            provider=provider_name, key_label=str(key_id), direction="output"
        ).inc(completion_tokens)

        # Record per-key usage for dashboard stats
        try:
            # Shielded: when a streaming client disconnects this runs inside a scope that
            # is already cancelled, where any other await would be interrupted.
            with anyio.CancelScope(shield=True):
                await record_usage(key_id, prompt_tokens + completion_tokens)
        except Exception as e:
            logger.warning(f"Failed to record usage for key {key_id}: {e}")

    async def _handle_failure(self, provider_name: str, key_id: int, error: Exception) -> None:
        """Returns if the next key is worth trying; re-raises if every key would fail alike."""
        if isinstance(error, UnsupportedParameterError):
            raise error  # nothing was sent, so there is nothing to count

        if not isinstance(error, httpx.HTTPStatusError):
            logger.error(f"Key id={key_id} unexpected error: {error}")
            self._count(provider_name, key_id, "error")
            return

        status = error.response.status_code
        if status == 429:
            logger.warning(f"Key id={key_id} got 429 — marking exhausted and retrying")
            await key_manager.mark_key_exhausted(key_id)
            self._count(provider_name, key_id, "rate_limited")
        elif status == 401:
            logger.warning(f"Key id={key_id} got 401 — invalid key, disabling and trying next")
            await key_manager.toggle_key(key_id, enabled=False)
            self._count(provider_name, key_id, "auth_error")
        elif status >= 500:
            logger.warning(f"Key id={key_id} got {status} — trying next key")
            self._count(provider_name, key_id, "server_error")
        else:
            # 4xx other than 429/401 — don't retry
            self._count(provider_name, key_id, "client_error")
            raise error

    @staticmethod
    def _count(provider_name: str, key_id: int, status: str) -> None:
        PROVIDER_REQUESTS.labels(
            provider=provider_name, key_label=str(key_id), status=status
        ).inc()

    @staticmethod
    def _exhausted(provider_name: str, keys: list, last_error: Exception | None) -> Exception:
        return Exception(
            f"All API keys exhausted for provider '{provider_name}'. "
            f"Tried {len(keys)} key(s). Last error: {last_error}"
        )
