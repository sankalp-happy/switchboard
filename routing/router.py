"""
Router — turns one request into upstream calls until one of them works:

    model alias ─► targets (provider + model) ─► each target's keys, best quota first

A failure moves on to the next key or the next target, unless the request itself is at
fault. See `_route` for the loop and `_handle_failure` for which failure does what.
"""

import logging
import time
from contextlib import aclosing
from functools import partial
from itertools import chain
from random import choices
from typing import Any, AsyncIterator, Callable

import anyio
import httpx

from core import alerts
from core.schemas import ChatCompletionRequest, ProviderResult, RouteTrace
from core.key_manager import key_manager, parse_retry_after
from core.database import list_custom_providers, record_usage
from core.routes import get_route
from core.config import settings
from core.metrics import (
    FALLBACKS,
    PROVIDER_REQUESTS,
    PROVIDER_LATENCY,
    KEY_SWITCHES,
    TOKENS_PROCESSED,
)
from gateway.errors import GatewayError
from providers.base import LLMProvider, UnsupportedParameterError
from providers.openai_compat import CustomProvider
from providers.groq_provider import GroqProvider
from providers.google_provider import GoogleProvider
from providers.anthropic_provider import AnthropicProvider
from routing.breaker import breakers

logger = logging.getLogger("switchboard.router")

CONNECTION_LOST = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)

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

    async def prepare(self, request: ChatCompletionRequest) -> dict | None:
        """
        Settle which provider and model are meant, so equal requests look equal from here on.
        Afterwards `provider` is None if and only if `model` is an alias, whose route is returned.
        """
        if not request.provider:
            if route := await get_route(request.model):
                request.provider = None
                return route
            # Model ids can contain slashes too, such as Groq's `openai/gpt-oss-120b`.
            prefix, _, rest = request.model.partition("/")
            if rest and prefix in {*BUILT_IN_PROVIDERS, *await list_custom_providers()}:
                request.provider, request.model = prefix, rest
            else:
                request.provider = self.provider_name
        try:
            await self.resolve_provider(request.provider)
        except ValueError as e:
            raise GatewayError(400, str(e), "invalid_request_error", param="provider") from e
        return None

    async def route_request(
        self, request: ChatCompletionRequest, trace: RouteTrace | None = None,
        call: Callable[..., AsyncIterator[Any]] | None = None,
    ) -> Any:
        """
        The first answer any target gives, or the most useful of their errors: a
        ProviderResult, or whatever `call` yields in place of a chat completion.
        """
        async with aclosing(self._route(request, trace, call or self.generate)) as results:
            return await anext(results)

    async def stream_request(
        self, request: ChatCompletionRequest, trace: RouteTrace | None = None,
        call: Callable[..., AsyncIterator[dict]] | None = None,
    ) -> AsyncIterator[dict]:
        """
        Like route_request, but yields OpenAI chunks as the provider produces them.

        Keys and targets fail over only until the first chunk is yielded. After that the
        client holds part of an answer, so any failure is raised, including a stream that
        just stops without a finish reason. Closing this generator closes the upstream request.
        """
        async with aclosing(self._route(request, trace, call or self.stream)) as chunks:
            async for chunk in chunks:
                yield chunk

    async def _targets(self, request: ChatCompletionRequest) -> list[tuple[str, str]]:
        """The (provider, model) pairs that can serve this request, in the order to try them."""
        route = None if request.provider else await get_route(request.model)
        if not route:
            return [(request.provider or self.provider_name, request.model)]
        targets = route["targets"]
        if route["strategy"] == "weighted":
            [first] = choices(range(len(targets)), [t["weight"] for t in targets])
            targets = [targets[first], *targets[:first], *targets[first + 1:]]
        return [(t["provider"], t["model"]) for t in targets]

    async def _route(
        self,
        request: ChatCompletionRequest,
        trace: RouteTrace | None,
        call: Callable[..., AsyncIterator[Any]],
    ) -> AsyncIterator[Any]:
        """
        Yield what `call` yields for the first key and target that work.

        A target whose circuit breaker is open, or whose keys are all used up, is put off, not
        dropped: if no other target answers, it is tried after all.
        """
        trace = trace if trace is not None else RouteTrace()
        targets = await self._targets(request)
        errors: list[Exception] = []
        previous = None  # the target of the last upstream call
        put_off: list = []
        resent = set()  # keys

        for last_resort, queue in ((False, [(t, None, False) for t in targets]), (True, put_off)):
            for target, keys, called in queue:
                provider_name, model = target
                try:
                    adapter = await self.resolve_provider(provider_name)
                except ValueError as e:  # deleted after the route was made
                    errors.append(GatewayError(503, str(e), "provider_unavailable"))
                    continue
                if keys is None:
                    keys = await key_manager.get_keys(provider_name)
                # ponytail: quota is known per key, not per model, so this also puts off another
                # model of the same provider. Track both if providers' per-model limits matter.
                wait = not last_resort and len(targets) > 1 and await key_manager.used_up(
                    provider_name)
                breaker = breakers[provider_name]
                attempt_request = request.model_copy(
                    update={"provider": provider_name, "model": model}
                )

                # Asked before every call, so an outage noticed on one key spares the others.
                while last_resort or (breaker.allows() and not wait):
                    api_key, key_id = next(keys, (None, None))
                    if key_id is None:
                        if not called:
                            await self._alert_if_keyless(provider_name)
                            errors.append(GatewayError(
                                503, f"No usable API key for provider '{provider_name}'. "
                                "Add or enable one.", "provider_unavailable",
                            ))
                        break
                    called = True
                    if target != (previous or targets[0]):
                        FALLBACKS.labels(
                            from_provider=(previous or targets[0])[0], to_provider=provider_name
                        ).inc()
                        logger.info(f"Falling back to {provider_name}/{model}")
                    elif previous and key_id != trace.key_id:
                        KEY_SWITCHES.inc()
                        logger.info(f"Switched to key id={key_id}")
                    previous = target
                    trace.provider, trace.provider_model = provider_name, model
                    trace.key_id, trace.usage = key_id, {}
                    trace.attempts += 1

                    started = False
                    with breaker.request():
                        try:
                            provider = adapter(api_key=api_key)
                            items = call(provider, provider_name, key_id, attempt_request, trace)
                            async with aclosing(items):
                                async for item in items:
                                    if not started:
                                        breaker.succeeded()
                                        started = True
                                    yield item
                            return
                        except Exception as e:
                            if started:
                                raise
                            if isinstance(e, CONNECTION_LOST) and key_id not in resent:
                                # Most likely a pooled connection that the provider closed just
                                # as it was used again, which says nothing about its health.
                                resent.add(key_id)
                                keys = chain([(api_key, key_id)], keys)
                                continue
                            errors.append(e)
                            if isinstance(e, UnsupportedParameterError):
                                trace.attempts -= 1  # refused by the adapter, never sent
                            if isinstance(e, httpx.TransportError) or _status(e) >= 500:
                                breaker.failed()
                            elif _status(e):
                                breaker.succeeded()  # it is up, whatever it thinks of the request
                            if not await self._handle_failure(provider_name, key_id, e):
                                break
                else:
                    put_off.append((target, keys, called))

        raise self._most_useful(errors, targets)

    async def generate(
        self, provider: LLMProvider, provider_name: str, key_id: int,
        request: ChatCompletionRequest, trace: RouteTrace,
    ) -> AsyncIterator[ProviderResult]:
        """One complete answer from one key."""
        result = await provider.generate(request)
        result.key_id = key_id
        trace.usage = result.response.usage.model_dump()
        await self.save_quota(key_id, result.rate_limit_headers)
        await self.record(
            provider_name, key_id, "success", result.latency_ms / 1000, trace.usage
        )
        yield result

    async def stream(
        self, provider: LLMProvider, provider_name: str, key_id: int,
        request: ChatCompletionRequest, trace: RouteTrace,
    ) -> AsyncIterator[dict]:
        """One streamed answer from one key."""
        wants_usage = (request.stream_options or {}).get("include_usage")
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
                        await self.save_quota(key_id, provider.stream_rate_limits)
                        started = True
                    yield chunk

            if unfinished:
                raise RuntimeError("Provider stream ended without a finish reason")
            status = "success"
            if wants_usage and usage:
                yield {**chunk, "choices": [], "usage": usage}
        except Exception:
            status = "error" if started else None  # _handle_failure counts the latter
            raise
        finally:
            if status:
                await self.record(provider_name, key_id, status, time.time() - start, usage)

    @staticmethod
    async def save_quota(key_id: int, headers: dict) -> None:
        try:
            await key_manager.update_rate_limits(key_id, headers)
        except Exception as e:  # not worth losing an answer over
            logger.warning(f"Failed to save the quota of key {key_id}: {e}")

    async def record(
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

    async def _handle_failure(self, provider_name: str, key_id: int, error: Exception) -> bool:
        """
        True if this provider's next key is worth trying, False if only another target is.
        Re-raises when the request itself is at fault and would fail anywhere.
        """
        if isinstance(error, UnsupportedParameterError):
            return False  # nothing was sent, so there is nothing to count

        status = _status(error)
        if not status:
            logger.error(f"Key id={key_id} unexpected error: {error!r}")
            self._count(provider_name, key_id, "error")
            return True
        if status == 429:
            logger.warning(f"Key id={key_id} got 429 — marking exhausted and retrying")
            await key_manager.mark_key_exhausted(
                key_id, error.response.headers.get("retry-after")
            )
            self._count(provider_name, key_id, "rate_limited")
            return True
        if status == 401:
            logger.warning(f"Key id={key_id} got 401 — invalid key, disabling and trying next")
            await key_manager.toggle_key(key_id, enabled=False)
            alerts.send(
                f"key:{key_id}", f'Key {key_id} of provider "{provider_name}" was disabled, '
                "because the provider refused it (401). Replace it in the dashboard.",
            )
            await self._alert_if_keyless(provider_name)
            self._count(provider_name, key_id, "auth_error")
            return True
        if status >= 500:
            logger.warning(f"Key id={key_id} got {status} — trying next key")
            self._count(provider_name, key_id, "server_error")
            return True

        self._count(provider_name, key_id, "client_error")
        if status in (400, 422):
            raise error
        # Such as an unknown model or a prompt too large for this one. Every key would get
        # the same answer, but another provider may not mind.
        return False

    @staticmethod
    async def _alert_if_keyless(provider_name: str) -> None:
        if not settings.ALERT_WEBHOOK_URL:
            return
        try:
            # Only if it has keys at all: callers can name a provider nobody has set up.
            if await key_manager.list_keys(provider_name) and not next(
                await key_manager.get_keys(provider_name), None
            ):
                alerts.send(
                    f"keyless:{provider_name}", f'Provider "{provider_name}" has no usable key '
                    "left. Requests to it fail until you add or enable one.",
                )
        except Exception as e:
            logger.warning(f"Could not check the keys of {provider_name} for an alert: {e!r}")

    @staticmethod
    def _count(provider_name: str, key_id: int, status: str) -> None:
        PROVIDER_REQUESTS.labels(
            provider=provider_name, key_label=str(key_id), status=status
        ).inc()

    @staticmethod
    def _most_useful(errors: list[Exception], targets: list[tuple[str, str]]) -> Exception:
        """Which of the errors to report once every target has failed."""
        def rank(error: Exception) -> tuple[int, float]:
            status = _status(error)
            if status == 429:  # the soonest time that a retry could work
                wait = parse_retry_after(error.response.headers.get("retry-after"))
                return 0, float("inf") if wait is None else wait
            # Not 401: that is about our key, but the caller would think of its own token.
            if 400 <= status < 500 and status != 401:
                return 1, 0
            if isinstance(error, GatewayError):
                return 3, 0
            if isinstance(error, UnsupportedParameterError):
                return 4, 0
            return 2, 0

        best = min(errors, key=rank)
        if rank(best)[0] != 2:
            return best
        last = [error for error in errors if rank(error)[0] == 2][-1]
        providers = ", ".join(dict.fromkeys(f"'{provider}'" for provider, _ in targets))
        summary = Exception(
            f"All API keys exhausted for provider {providers}. "
            f"{len(errors)} attempt(s) failed. Last error: "
            # httpx's own text has the provider's URL in it, which is not the caller's business.
            f"{f'the provider answered {_status(last)}' if _status(last) else last}"
        )
        summary.__cause__ = last
        return summary


def _status(error: Exception) -> int:
    """The HTTP status a provider answered with, or 0 if it did not answer."""
    if not isinstance(error, httpx.HTTPStatusError):
        return 0
    response = error.response
    # Google says 400 to an invalid key. The start of the message is compared, not a
    # substring, so that no caller can get a key disabled by having its own text quoted.
    if (
        response.status_code == 400
        and response.request.url.host == "generativelanguage.googleapis.com"
        and str(GatewayError.from_upstream(response).error["message"])
        .startswith("API key not valid")
    ):
        return 401
    return response.status_code
