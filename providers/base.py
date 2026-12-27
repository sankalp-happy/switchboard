import json
from abc import ABC, abstractmethod
from typing import AsyncIterator, Dict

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
    base_url: str
    headers: Dict[str, str]
    # Quota headers of a streaming response; set before the first event is yielded.
    stream_rate_limits: Dict[str, str] = {}

    @abstractmethod
    async def generate(self, request: ChatCompletionRequest) -> ProviderResult:
        """Send a request and return ProviderResult (response + metadata/headers)."""
        pass

    @abstractmethod
    def stream(self, request: ChatCompletionRequest) -> AsyncIterator[dict]:
        """
        Yield OpenAI `chat.completion.chunk` dicts, and raise if the provider fails.

        Put token counts in `usage` on any chunk as soon as they are known; the latest
        wins. The router checks that the stream finished and formats usage for the client.
        """
        pass

    async def _events(self, payload: dict) -> AsyncIterator[dict]:
        """POST a streaming request and yield the JSON payload of each server-sent event."""
        async with (
            httpx.AsyncClient(timeout=TIMEOUT) as client,
            client.stream("POST", self.base_url, headers=self.headers, json=payload) as response,
        ):
            if not response.is_success:
                await response.aread()  # keep the error body readable after the stream closes
                response.raise_for_status()
            self.stream_rate_limits = rate_limit_headers(response)

            # Not aiter_lines(): it also splits on characters such as U+2028, which are
            # legal inside a JSON string.
            buffer = b""
            async for data in response.aiter_bytes():
                *lines, buffer = (buffer + data).split(b"\n")
                for line in lines:
                    event = line.removeprefix(b"data:").strip()
                    if not line.startswith(b"data:") or not event:
                        continue
                    if event == b"[DONE]":
                        return
                    event = json.loads(event)
                    if not isinstance(event, dict) or event.get("error"):
                        raise RuntimeError(f"Provider sent an error mid-stream: {event}")
                    yield event

    @abstractmethod
    async def health_check(self) -> bool:
        pass

    @abstractmethod
    async def get_cost_per_token(self) -> Dict[str, float]:
        """Returns input and output cost per token"""
        pass
