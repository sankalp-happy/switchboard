from abc import ABC, abstractmethod
from typing import Dict

import httpx

from core.schemas import ChatCompletionRequest, ProviderResult

# The read timeout is the longest silence allowed, not a limit on the whole request.
# Without streaming, though, a completion is silent until it is finished, so this has
# to be long enough to generate a few thousand tokens.
TIMEOUT = httpx.Timeout(30.0, read=120.0)


class UnsupportedParameterError(ValueError):
    """The provider has no equivalent for something the caller asked for."""

    def __init__(self, message: str, param: str):
        super().__init__(message)
        self.param = param


def rate_limit_headers(response: httpx.Response) -> Dict[str, str]:
    """The headers core/key_manager.py tracks quota with."""
    return {k: v for k, v in response.headers.items() if k.lower().startswith("x-ratelimit")}


class LLMProvider(ABC):
    @abstractmethod
    async def generate(self, request: ChatCompletionRequest) -> ProviderResult:
        """Send a request and return ProviderResult (response + metadata/headers)."""
        pass

    @abstractmethod
    async def health_check(self) -> bool:
        pass

    @abstractmethod
    async def get_cost_per_token(self) -> Dict[str, float]:
        """Returns input and output cost per token"""
        pass
