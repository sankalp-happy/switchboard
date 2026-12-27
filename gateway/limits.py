"""Per-caller limits, checked before any provider work can cost quota."""

import json
import math
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from fnmatch import fnmatchcase

from core import alerts, client_keys, pricing
from core.schemas import ChatCompletionRequest
from gateway.auth import Caller
from gateway.errors import GatewayError

WINDOW_SECONDS = 60.0

_now = time.monotonic


class _Window:
    """How much was used in the last 60 seconds."""

    def __init__(self):
        self._entries: deque[tuple[float, int]] = deque()  # (when, amount), oldest first
        self.total = 0

    def add(self, amount: int, now: float) -> None:
        self._entries.append((now, amount))
        self.total += amount

    def expire(self, now: float) -> bool:
        """Drop what is too old. True if nothing is left."""
        while self._entries and self._entries[0][0] + WINDOW_SECONDS <= now:
            self.total -= self._entries.popleft()[1]
        return not self._entries

    def wait(self, limit: int, now: float) -> float:
        """Seconds until usage is below `limit`, or 0 if it is now."""
        self.expire(now)
        total, seconds = self.total, 0.0
        for when, amount in self._entries:
            if total < limit:
                break
            total -= amount
            seconds = when + WINDOW_SECONDS - now
        return seconds


# ponytail: in this process only, so limits reset on restart and N workers would allow N times
# the limit. The gateway runs as one process; move the windows to Redis if that changes.
_requests: dict[str, _Window] = defaultdict(_Window)
_tokens: dict[str, _Window] = defaultdict(_Window)
_last_sweep = 0.0
# What requests still running are expected to use: (tokens, USD) each.
_held: dict[str, list[tuple[int, float]]] = {}
# ponytail: nobody knows a reply's length in advance, so a longer one can still overshoot a
# limit. Reserve max_tokens instead if a limit must never be passed; callers that always send
# a large max_tokens could then hardly run two requests at once.
REPLY_ESTIMATE = 1000

# Fields that make a provider use another model or a dearer tier than the one checked here.
STEERING_FIELDS = ("models", "route", "service_tier", "speed")
STANDARD_TIERS = ("auto", "default", "flex", "standard_only")


def _sweep(now: float) -> None:
    """Once a minute, forget callers that went quiet, or their windows would stay forever."""
    global _last_sweep
    if now - _last_sweep < WINDOW_SECONDS:
        return
    _last_sweep = now
    for windows in (_requests, _tokens):
        for caller_id in [c for c, window in windows.items() if window.expire(now)]:
            del windows[caller_id]


def model_allowed(caller: Caller, provider: str | None, model: str) -> bool:
    """`provider` is None when `model` is a route alias."""
    if not caller.allowed_models:
        return True
    # An entry with a slash always names the provider. Matching it against a bare model too
    # would let `groq/*` admit a model called `groq/x` on some other provider.
    return any(
        fnmatchcase(f"{provider}/{model}" if provider and "/" in entry else model, entry)
        for entry in caller.allowed_models
    )


def check_steering(caller: Caller, fields: dict) -> None:
    """`fields` are the parameters of a request that the gateway passes on without reading."""
    if caller.budget_usd is None and not caller.allowed_models:
        return
    for name in STEERING_FIELDS:
        value = fields.get(name)
        if value and not (name == "service_tier" and value in STANDARD_TIERS):
            raise GatewayError(
                400, f"'{name}' cannot be used with a token that has a budget or a list of "
                "allowed models.", "invalid_request_error", param=name,
            )


def estimate_tokens(text_bytes: int) -> int:
    """About four bytes per token, rounded up."""
    return -(-text_bytes // 4)


def prompt_estimate(request: ChatCompletionRequest) -> int:
    """Roughly the prompt's tokens. Images and files are left out: their size says nothing."""
    size = len(json.dumps(request.tools)) if request.tools else 0
    for message in request.messages:
        content = message.content
        parts = [content] if isinstance(content, str) else [p.get("text") for p in content or []]
        size += sum(len(part.encode("utf-8", "replace")) for part in parts if isinstance(part, str))
        size += len(json.dumps(message.tool_calls)) if message.tool_calls else 0
    return estimate_tokens(size)


def _alert_budget(caller: Caller, spent: float) -> None:
    percent = next((p for p in (100, 80) if spent >= caller.budget_usd * p / 100), None)
    if percent is None:
        return
    period = datetime.now(timezone.utc).strftime(
        "%Y-%m" if caller.budget_period == "month" else "%Y-%m-%d")
    alerts.send(
        # With the amount, so that a raised budget is watched anew.
        f"budget:{caller.client_key_id}:{period}:{caller.budget_usd}:{percent}",
        f'Client "{caller.name}" has used {"up" if percent == 100 else f"over {percent}% of"} its '
        f"budget of ${caller.budget_usd:g} for this {caller.budget_period} (UTC)."
        + (" Its requests are refused until the next one." if percent == 100 else ""),
        once=True,
    )


async def check(
    caller: Caller, request: ChatCompletionRequest, route: dict | None = None
) -> tuple[int, float] | None:
    """
    Raises GatewayError if the caller may not make this request now. `route` is what
    Router.prepare returned. The result must be given to release() when the request is over.
    """
    if not model_allowed(caller, request.provider, request.model):
        raise GatewayError(
            403, f"This token may not use the model '{request.model}'.",
            "invalid_request_error", param="model", code="model_not_allowed",
        )

    check_steering(caller, request.model_extra or {})
    has_budget = caller.budget_usd is not None and caller.client_key_id is not None
    tokens = usd = 0
    if has_budget or caller.tpm_limit is not None:
        prompt = prompt_estimate(request)
        limit = request.max_completion_tokens or request.max_tokens or REPLY_ESTIMATE
        reply = max(0, min(limit, REPLY_ESTIMATE)) * (request.n or 1)
        tokens = prompt + reply
    if has_budget:
        targets = route["targets"] if route else [request.model_dump(include={"provider", "model"})]
        for target in targets:
            price = await pricing.find(target["provider"], target["model"])
            if not price:
                # Or the budget could be dodged with any model, or spelling, that has no price.
                raise GatewayError(
                    403, f"This token has a budget, so it can only use models with a known price. "
                    f"'{target['provider']}/{target['model'][:200]}' has none; an operator can "
                    "add one under Prices.", "invalid_request_error", param="model",
                    code="model_not_priced",
                )
            usd = max(usd, price.cost(prompt, reply))
        spent = await client_keys.period_spend(caller.client_key_id, caller.budget_period)
        _alert_budget(caller, spent)
        if spent >= caller.budget_usd:
            raise GatewayError(
                429, f"This token has used its budget of ${caller.budget_usd:g} for this "
                f"{caller.budget_period} (UTC).", "insufficient_quota", code="insufficient_quota",
            )
        if spent + sum(held[1] for held in _held.get(caller.id, ())) >= caller.budget_usd:
            raise GatewayError(
                429, "This token's running requests may use up the rest of its budget. Try again "
                "when they have finished.", "requests", headers={"Retry-After": "1"},
                code="rate_limit_exceeded",
            )

    # No await from here on: checking and reserving must be one step, or concurrent requests
    # would all see the same free slot.
    now = _now()
    _sweep(now)
    waits = []
    if caller.rpm_limit is not None:
        waits.append((_requests[caller.id].wait(caller.rpm_limit, now), "requests", caller.rpm_limit))
    if caller.tpm_limit is not None:
        window = _tokens[caller.id]
        seconds = window.wait(caller.tpm_limit, now)
        if not seconds and window.total + sum(
            held[0] for held in _held.get(caller.id, ())
        ) >= caller.tpm_limit:
            seconds = 1.0  # a guess: a request that is still running holds the rest
        waits.append((seconds, "tokens", caller.tpm_limit))
    seconds, unit, limit = max(waits, default=(0.0, "", 0))
    if seconds > 0:
        retry_after = math.ceil(seconds)
        raise GatewayError(
            429, f"Rate limit reached: {limit} {unit} per minute. Try again in {retry_after}s.",
            unit, headers={"Retry-After": str(retry_after)}, code="rate_limit_exceeded",
        )
    if caller.rpm_limit is not None:
        _requests[caller.id].add(1, now)
    if not tokens:
        return None
    held = (tokens, usd)
    _held.setdefault(caller.id, []).append(held)
    return held


def release(caller: Caller, held: tuple[int, float] | None) -> None:
    """Forget what check() set aside, once the real usage has been counted."""
    if held:
        _held[caller.id].remove(held)
        if not _held[caller.id]:
            del _held[caller.id]


def settle(caller: Caller, tokens: int) -> None:
    """Count the tokens a finished request used towards the caller's tokens per minute."""
    if caller.tpm_limit is not None and tokens > 0:
        _tokens[caller.id].add(tokens, _now())
