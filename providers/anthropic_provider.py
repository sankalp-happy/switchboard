"""
Adapter for Anthropic's Messages API, which is not OpenAI-compatible: requests and
responses are translated both ways here so the rest of the gateway only ever sees
the OpenAI shape.
"""

import json
import time
from contextlib import aclosing
from typing import Any, AsyncIterator, List

import httpx

from core import http
from providers.base import (
    LLMProvider,
    UnsupportedParameterError,
    rate_limit_headers,
)
from core.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    ChatChoice,
    Usage,
    ProviderResult,
)
from core.config import settings

# The API requires max_tokens; OpenAI callers may omit it. Every current model
# allows at least 64k, and thinking counts toward the limit. A reply that hits it
# comes back with finish_reason "length".
DEFAULT_MAX_TOKENS = 8192

FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}

# Settings Anthropic has no equivalent for, at the value that asks for nothing.
NO_OP_PARAMS = {
    "n": 1,
    "frequency_penalty": 0,
    "presence_penalty": 0,
    "logprobs": False,
    "store": False,
}


def _content_blocks(content: Any) -> List[dict]:
    """OpenAI message content (string, parts or null) -> Anthropic content blocks."""
    if not content:
        return []  # Anthropic rejects empty text blocks
    if isinstance(content, str):
        return [{"type": "text", "text": content}]

    blocks = []
    for part in content:
        kind = part.get("type")
        if kind == "text":
            if part.get("text"):
                blocks.append(part)
        elif kind == "image_url":
            # `detail` is a resolution hint Anthropic does not have.
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if not isinstance(url, str):
                raise UnsupportedParameterError("An image_url part needs a url.", "messages")
            if url.startswith("data:"):
                header, _, data = url.partition(",")
                media_type = header.removeprefix("data:").removesuffix(";base64")
                source = {"type": "base64", "media_type": media_type, "data": data}
            else:
                source = {"type": "url", "url": url}
            blocks.append({"type": "image", "source": source})
        else:
            raise UnsupportedParameterError(
                f"Content part type '{kind}' is not supported for provider 'anthropic'.",
                "messages",
            )
    return blocks


def _tool_use_block(call: dict) -> dict:
    function = call.get("function") or {}
    try:
        arguments = json.loads(function.get("arguments") or "{}")
    except (TypeError, ValueError):
        arguments = None
    if not isinstance(arguments, dict):
        raise UnsupportedParameterError(
            f"Tool call '{call.get('id')}' needs function arguments that are a JSON object.",
            "messages",
        )
    return {
        "type": "tool_use",
        "id": call.get("id"),
        "name": function.get("name"),
        "input": arguments,
    }


def _tool(tool: dict) -> dict:
    if tool.get("type") != "function":
        raise UnsupportedParameterError(
            f"Tool type '{tool.get('type')}' is not supported for provider 'anthropic'.", "tools"
        )
    function = tool.get("function") or {}
    result = {
        "name": function.get("name"),
        "input_schema": {"type": "object", **(function.get("parameters") or {})},
    }
    for optional in ("description", "strict"):
        if function.get(optional) is not None:
            result[optional] = function[optional]
    return result


def _tool_choice(choice: Any) -> dict:
    simple = {"auto": "auto", "none": "none", "required": "any"}
    if isinstance(choice, str) and choice in simple:
        return {"type": simple[choice]}
    if isinstance(choice, dict) and choice.get("type") == "function":
        return {"type": "tool", "name": (choice.get("function") or {}).get("name")}
    raise UnsupportedParameterError(
        "This tool_choice is not supported for provider 'anthropic'.", "tool_choice"
    )


def _output_format(response_format: dict) -> dict | None:
    kind = response_format.get("type")
    if kind == "text":
        return None  # the default
    if kind == "json_schema":
        schema = (response_format.get("json_schema") or {}).get("schema")
        return {"type": "json_schema", "schema": schema}
    raise UnsupportedParameterError(
        f"response_format type '{kind}' is not supported for provider 'anthropic'.",
        "response_format",
    )


def _usage(data: dict) -> Usage:
    # Cached input is reported separately; OpenAI's prompt_tokens includes it.
    prompt = sum(
        data.get(field) or 0
        for field in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    completion = data.get("output_tokens") or 0
    read = data.get("cache_read_input_tokens") or 0
    written = data.get("cache_creation_input_tokens") or 0
    # OpenAI has no field for writes, but they cost more than other input.
    details = {"cached_tokens": read, "cache_write_tokens": written}
    return Usage(
        prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion,
        **({"prompt_tokens_details": details} if read or written else {}),
    )


def _merge_usage(usage: dict, event: dict) -> dict:
    """Counts in a stream are cumulative, not increments; null means not reported here."""
    counts = (event.get("message") or event).get("usage") or {}
    return usage | {k: v for k, v in counts.items() if v is not None}


class AnthropicProvider(LLMProvider):
    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or getattr(settings, "ANTHROPIC_API_KEY", "")
        self.base_url = "https://api.anthropic.com/v1/messages"
        self.headers = {
            "x-api-key": self.api_key,
            # Not 2026-10-21: that version rejects `temperature` and `top_p` on every
            # model, and older models still accept them.
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

    async def _post(self, payload: dict) -> tuple[httpx.Response, float]:
        """Returns (response, latency in ms)."""
        start = time.time()
        response = await http.client().post(self.base_url, headers=self.headers, json=payload)
        response.raise_for_status()
        return response, (time.time() - start) * 1000

    async def generate(self, request: ChatCompletionRequest) -> ProviderResult:
        response, latency_ms = await self._post(self._build_payload(request))
        data = response.json()

        # Thinking blocks have no OpenAI equivalent and are left out.
        blocks = data.get("content") or []
        text = "".join(b["text"] for b in blocks if b.get("type") == "text")
        message = {"role": "assistant", "content": text or None}
        tool_calls = [
            {
                "id": b["id"],
                "type": "function",
                "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {})},
            }
            for b in blocks
            if b.get("type") == "tool_use"
        ]
        if tool_calls:
            message["tool_calls"] = tool_calls

        stop_reason = data.get("stop_reason")
        now = int(time.time())
        chat_response = ChatCompletionResponse(
            id=data.get("id") or f"chatcmpl-{now}",
            object="chat.completion",
            created=now,
            model=data.get("model") or request.model,
            choices=[
                ChatChoice(
                    index=0,
                    message=ChatMessage(**message),
                    finish_reason=FINISH_REASONS.get(stop_reason, stop_reason),
                )
            ],
            usage=_usage(data.get("usage") or {}),
        )

        return ProviderResult(
            response=chat_response,
            provider="anthropic",
            latency_ms=latency_ms,
            rate_limit_headers=rate_limit_headers(response),
        )

    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[dict]:
        payload = {**self._build_payload(request), "stream": True}
        base = {"object": "chat.completion.chunk", "created": int(time.time())}
        usage: dict = {}
        tool_index = -1
        has_arguments = True

        def chunk(delta: dict, finish_reason: str | None = None) -> dict:
            choice = {"index": 0, "delta": delta, "finish_reason": finish_reason}
            return {**base, "choices": [choice], "usage": _usage(usage).model_dump()}

        def tool_delta(call: dict) -> dict:
            return chunk({"tool_calls": [{"index": tool_index, **call}]})

        async with aclosing(self._events(payload)) as events:
            async for event in events:
                kind = event.get("type")
                if kind == "message_start":
                    message = event["message"]
                    base |= {"id": message["id"], "model": message["model"]}
                    usage = _merge_usage(usage, event)
                    yield chunk({"role": "assistant", "content": ""})

                elif kind == "content_block_start" and event["content_block"]["type"] == "tool_use":
                    block = event["content_block"]
                    tool_index += 1
                    has_arguments = False
                    yield tool_delta({
                        "id": block["id"],
                        "type": "function",
                        "function": {"name": block["name"], "arguments": ""},
                    })

                elif kind == "content_block_delta":
                    delta = event["delta"]
                    if delta["type"] == "text_delta":
                        yield chunk({"content": delta["text"]})
                    elif delta["type"] == "input_json_delta" and delta["partial_json"]:
                        has_arguments = True
                        yield tool_delta({"function": {"arguments": delta["partial_json"]}})

                elif kind == "content_block_stop" and not has_arguments:
                    # A call without arguments streams no JSON, but callers parse the result.
                    has_arguments = True
                    yield tool_delta({"function": {"arguments": "{}"}})

                elif kind == "message_delta":
                    usage = _merge_usage(usage, event)
                    if stop_reason := event["delta"].get("stop_reason"):
                        yield chunk({}, FINISH_REASONS.get(stop_reason, stop_reason))

    def _build_payload(self, request: ChatCompletionRequest) -> dict:
        """
        Translate the request. Every parameter is popped off `params` as it is handled;
        whatever is left at the end is rejected rather than silently dropped.
        """
        params = request.model_dump(
            exclude={"provider", "messages", "stream", "stream_options"},
            exclude_unset=True,
            exclude_none=True,
        )
        system, messages = self._build_messages(request)

        max_tokens = params.pop("max_tokens", DEFAULT_MAX_TOKENS)
        payload = {
            "model": params.pop("model"),
            "messages": messages,
            "max_tokens": params.pop("max_completion_tokens", max_tokens),
        }
        if system:
            payload["system"] = system

        for name in ("temperature", "top_p"):
            if name in params:
                payload[name] = params.pop(name)
        if "stop" in params:
            stop = params.pop("stop")
            payload["stop_sequences"] = [stop] if isinstance(stop, str) else stop
        if "user" in params:
            payload["metadata"] = {"user_id": params.pop("user")}

        output_config = {}
        if "reasoning_effort" in params:
            output_config["effort"] = params.pop("reasoning_effort")
        if output_format := _output_format(params.pop("response_format", {"type": "text"})):
            output_config["format"] = output_format
        if output_config:
            payload["output_config"] = output_config

        tools = params.pop("tools", None)
        choice = params.pop("tool_choice", None)
        parallel = params.pop("parallel_tool_calls", True)
        if tools:
            payload["tools"] = [_tool(tool) for tool in tools]
        if tools or choice not in (None, "auto", "none"):
            tool_choice = _tool_choice(choice or "auto")
            if not parallel and tool_choice["type"] != "none":
                tool_choice["disable_parallel_tool_use"] = True
            payload["tool_choice"] = tool_choice

        for name, value in params.items():
            if name not in NO_OP_PARAMS or value != NO_OP_PARAMS[name]:
                raise UnsupportedParameterError(
                    f"Parameter '{name}' is not supported for provider 'anthropic'.", name
                )
        return payload

    def _build_messages(self, request: ChatCompletionRequest) -> tuple[List[dict], List[dict]]:
        """Returns (system blocks, messages)."""
        system: List[dict] = []
        messages: List[dict] = []
        for msg in request.messages:
            for field in ("function_call", "audio"):
                if msg.model_extra.get(field):
                    raise UnsupportedParameterError(
                        f"Message field '{field}' is not supported for provider 'anthropic'.",
                        "messages",
                    )
            blocks = _content_blocks(msg.content)
            if msg.role in ("system", "developer"):
                system += blocks
                continue
            if msg.role == "tool":
                role = "user"
                result = {"type": "tool_result", "tool_use_id": msg.tool_call_id}
                if blocks:
                    result["content"] = blocks
                blocks = [result]
            elif msg.role in ("user", "assistant"):
                role = msg.role
                blocks += [_tool_use_block(call) for call in msg.tool_calls or []]
            else:
                raise UnsupportedParameterError(
                    f"Message role '{msg.role}' is not supported for provider 'anthropic'.",
                    "messages",
                )
            # Results of parallel tool calls must share one user message.
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"] += blocks
            elif blocks:
                messages.append({"role": role, "content": blocks})
        return system, messages


class NativeAnthropicProvider(AnthropicProvider):
    """
    Sends a Messages API request as the caller wrote it, except for `model`.

    What it returns has the OpenAI shape only as far as the router reads it: usage, and whether
    the answer is finished. Anthropic's own JSON is in `native`, for gateway/messages.py.
    """

    def __init__(self, api_key: str, body: dict, headers: dict):
        super().__init__(api_key)
        self.body = body
        self.headers = {**self.headers, **headers}

    async def generate(self, request: ChatCompletionRequest) -> ProviderResult:
        response, latency_ms = await self._post({**self.body, "model": request.model})
        data = response.json()
        return ProviderResult(
            response=ChatCompletionResponse(
                id=data.get("id") or "", created=int(time.time()), model=request.model,
                choices=[], usage=_usage(data.get("usage") or {}), native=response.content,
            ),
            provider="anthropic",
            latency_ms=latency_ms,
            rate_limit_headers=rate_limit_headers(response),
        )

    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[dict]:
        usage: dict = {}
        payload = {**self.body, "model": request.model}
        async with aclosing(self._events(payload)) as events:
            async for event in events:
                usage = _merge_usage(usage, event)
                # Not at the stop_reason: a stream cut off after it lacks its last events.
                finished = "stop" if event.get("type") == "message_stop" else None
                yield {
                    "choices": [{"index": 0, "finish_reason": finished}],
                    "usage": _usage(usage).model_dump(),
                    "native": event,
                }

    async def count_tokens(self, model: str) -> dict:
        response = await http.client().post(
            f"{self.base_url}/count_tokens", headers=self.headers, json={**self.body, "model": model}
        )
        if response.status_code == 429 or response.status_code >= 500:
            # This endpoint has rate limits of its own, so neither the key nor the provider may
            # be marked as unusable for messages. Not an HTTPStatusError, which would do that.
            raise RuntimeError(f"count_tokens answered {response.status_code}")
        response.raise_for_status()
        return response.json()
