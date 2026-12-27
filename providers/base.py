import json
import math
from abc import ABC, abstractmethod
from contextlib import suppress
from datetime import datetime, timezone
from typing import AsyncIterator, Dict

import anyio
import httpx

from core import http
from core.http import TIMEOUT  # noqa: F401  (imported from here elsewhere)
from core.schemas import ChatCompletionRequest, ProviderResult


class UnsupportedParameterError(ValueError):
    """The provider has no equivalent for something the caller asked for."""

    def __init__(self, message: str, param: str):
        super().__init__(message)
        self.param = param


class ProviderStreamError(RuntimeError):
    """The provider reported a failure inside a stream that had begun with a 200."""

    def __init__(self, event):
        super().__init__(f"Provider sent an error mid-stream: {event}")
        self.event = event


def rate_limit_headers(response: httpx.Response) -> Dict[str, str]:
    """The headers core/key_manager.py tracks quota with."""
    result = {k: v for k, v in response.headers.items() if k.lower().startswith("x-ratelimit")}

    # Anthropic has its own names, and says when a limit resets instead of in how long.
    for limit in ("requests", "tokens"):
        for field in ("limit", "remaining", "reset"):
            value = response.headers.get(f"anthropic-ratelimit-{limit}-{field}")
            if value and field == "reset":
                try:
                    left = datetime.fromisoformat(value) - datetime.now(timezone.utc)
                except (TypeError, ValueError):
                    continue
                value = f"{max(0, math.ceil(left.total_seconds()))}s"
            if value:
                result[f"x-ratelimit-{field}-{limit}"] = value
    return result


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
        async with http.client().stream(
            "POST", self.base_url, headers=self.headers, json=payload
        ) as response:
            if not response.is_success:
                await response.aread()  # keep the error body readable after the stream closes
                response.raise_for_status()
            self.stream_rate_limits = rate_limit_headers(response)

            # Not aiter_lines(): it also splits on characters such as U+2028, which are
            # legal inside a JSON string.
            buffer = b""
            body = response.aiter_bytes()
            async for data in body:
                *lines, buffer = (buffer + data).split(b"\n")
                for line in lines:
                    event = line.removeprefix(b"data:").strip()
                    if not line.startswith(b"data:") or not event:
                        continue
                    if event == b"[DONE]":
                        # The connection can only be reused if the body is read to its end,
                        # which should follow at once. The answer is complete either way.
                        with anyio.move_on_after(0.5), suppress(httpx.HTTPError):
                            async for _ in body:
                                pass
                        return
                    event = json.loads(event)
                    if not isinstance(event, dict) or event.get("error"):
                        raise ProviderStreamError(event)
                    yield event
