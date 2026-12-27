import time
from contextlib import aclosing
from typing import AsyncIterator

from core import http
from providers.base import LLMProvider, rate_limit_headers
from core.schemas import ChatCompletionRequest, ChatCompletionResponse, ProviderResult


class OpenAICompatProvider(LLMProvider):
    """
    Shared adapter for vendors with an OpenAI-compatible endpoint. Requests and
    responses pass through as they are; subclasses supply `name`, `base_url` and a key.
    """
    name: str
    base_url: str

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _payload(self, request: ChatCompletionRequest) -> dict:
        payload = request.model_dump(exclude_unset=True, exclude={"provider"})
        # OpenAI's reasoning models refuse the old name, which many callers and both of the
        # translated APIs use. Other vendors may know only that one, so it is not changed there.
        if self.base_url.startswith("https://api.openai.com/") and "max_tokens" in payload:
            limit = payload.pop("max_tokens")
            payload.setdefault("max_completion_tokens", limit)
        return payload

    async def generate(self, request: ChatCompletionRequest) -> ProviderResult:
        payload = self._payload(request)
        start = time.time()
        response = await http.client().post(self.base_url, headers=self.headers, json=payload)
        response.raise_for_status()
        latency_ms = (time.time() - start) * 1000
        data = response.json()

        # Fill in what a partial response may leave out, keep everything else.
        choices = [
            {
                **item,
                "index": item.get("index", i),
                "message": {"role": "assistant", "content": None, **(item.get("message") or {})},
            }
            for i, item in enumerate(data.get("choices") or [])
        ]
        now = int(time.time())
        chat_response = ChatCompletionResponse(**{
            **data,
            "id": data.get("id") or f"chatcmpl-{now}",
            "object": "chat.completion",
            "created": data.get("created") or now,
            "model": data.get("model") or request.model,
            "choices": choices,
            "usage": data.get("usage") or {},
        })

        return ProviderResult(
            response=chat_response,
            provider=self.name,
            latency_ms=latency_ms,
            rate_limit_headers=rate_limit_headers(response),
        )

    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[dict]:
        payload = self._payload(request)
        # Always ask for usage: per-key accounting needs it even if the caller does not.
        payload["stream_options"] = {**(request.stream_options or {}), "include_usage": True}
        async with aclosing(self._events(payload)) as events:
            async for chunk in events:
                # Groq can report usage, or why it stopped early, in a field of its own.
                groq = chunk.get("x_groq") or {}
                if groq.get("error"):
                    raise RuntimeError(f"Provider sent an error mid-stream: {groq['error']}")
                chunk["usage"] = chunk.get("usage") or groq.get("usage")
                yield chunk


class CustomProvider(OpenAICompatProvider):
    """A provider added at runtime through POST /admin/providers."""

    def __init__(self, name: str, base_url: str, api_key: str):
        super().__init__(api_key)
        self.name = name
        # Stored the way OpenAI clients take it, without the endpoint path.
        self.base_url = f"{base_url}/chat/completions"
