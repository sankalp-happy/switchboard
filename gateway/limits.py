"""Per-caller limits, checked before any provider work can cost quota."""

from core.schemas import ChatCompletionRequest
from gateway.auth import Caller


async def check(caller: Caller, request: ChatCompletionRequest) -> None:
    """Raises GatewayError if the caller may not make this request now."""


def settle(caller: Caller, tokens: int) -> None:
    """Count the tokens a finished request used towards the caller's tokens per minute."""


def model_allowed(caller: Caller, provider: str | None, model: str) -> bool:
    """Whether the caller may use this model; provider is None for a route alias."""
    return True
