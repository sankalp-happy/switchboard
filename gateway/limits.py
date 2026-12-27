"""Per-caller limits, checked before any provider work can cost quota."""

import math
import time
from collections import defaultdict, deque
from fnmatch import fnmatchcase

from core import client_keys
from core.schemas import ChatCompletionRequest
from gateway.auth import Caller
from gateway.errors import GatewayError

WINDOW_SECONDS = 60.0

_now = time.monotonic


class _Window:
    """How much was used in the last 60 seconds."""

    def __init__(self):
        self._entries: deque[tuple[float, int]] = deque()  # (when, amount), oldest first
        self._total = 0

    def add(self, amount: int, now: float) -> None:
        self._entries.append((now, amount))
        self._total += amount

    def expire(self, now: float) -> bool:
        """Drop what is too old. True if nothing is left."""
        while self._entries and self._entries[0][0] + WINDOW_SECONDS <= now:
            self._total -= self._entries.popleft()[1]
        return not self._entries

    def wait(self, limit: int, now: float) -> float:
        """Seconds until usage is below `limit`, or 0 if it is now."""
        self.expire(now)
        total, seconds = self._total, 0.0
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


async def check(caller: Caller, request: ChatCompletionRequest) -> None:
    """Raises GatewayError if the caller may not make this request now."""
    if not model_allowed(caller, request.provider, request.model):
        raise GatewayError(
            403, f"This token may not use the model '{request.model}'.",
            "invalid_request_error", param="model", code="model_not_allowed",
        )

    # ponytail: requests already running are not in the sum yet, so a burst can overshoot the
    # budget by what it costs. Reserve an estimated cost here if that ever matters.
    if caller.budget_usd is not None and caller.client_key_id is not None:
        spent = await client_keys.period_spend(caller.client_key_id, caller.budget_period)
        if spent >= caller.budget_usd:
            raise GatewayError(
                429, f"This token has used its budget of ${caller.budget_usd:g} for this "
                f"{caller.budget_period} (UTC).", "insufficient_quota", code="insufficient_quota",
            )

    # No await from here on: checking and reserving must be one step, or concurrent requests
    # would all see the same free slot.
    now = _now()
    _sweep(now)
    waits = []
    if caller.rpm_limit is not None:
        waits.append((_requests[caller.id].wait(caller.rpm_limit, now), "requests", caller.rpm_limit))
    if caller.tpm_limit is not None:
        # Only finished requests are counted: nobody knows a reply's length in advance.
        waits.append((_tokens[caller.id].wait(caller.tpm_limit, now), "tokens", caller.tpm_limit))
    seconds, unit, limit = max(waits, default=(0.0, "", 0))
    if seconds > 0:
        retry_after = math.ceil(seconds)
        raise GatewayError(
            429, f"Rate limit reached: {limit} {unit} per minute. Try again in {retry_after}s.",
            unit, headers={"Retry-After": str(retry_after)}, code="rate_limit_exceeded",
        )
    if caller.rpm_limit is not None:
        _requests[caller.id].add(1, now)


def settle(caller: Caller, tokens: int) -> None:
    """Count the tokens a finished request used towards the caller's tokens per minute."""
    if caller.tpm_limit is not None and tokens > 0:
        _tokens[caller.id].add(tokens, _now())
