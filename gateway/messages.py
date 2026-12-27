"""
Anthropic-compatible POST /v1/messages, served by any provider.

    Messages request ─► ChatCompletionRequest ─► complete() ─► Messages response / events

ponytail: a request for provider 'anthropic' is translated to the OpenAI shape and back,
which loses thinking, cache_control, top_k and strict tools. If Claude behind this endpoint
matters, pass the body through to api.anthropic.com untouched instead of translating it.
"""

import base64
import hashlib
import json
import logging
import uuid
from typing import Any, AsyncIterator, Dict, List, Literal, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from core.request_log import redact
from core.schemas import ChatCompletionRequest
from gateway.auth import Caller, require_client
from gateway.completions import ChunkStream, EventStreamResponse, complete
from gateway.errors import GatewayError

logger = logging.getLogger("switchboard.messages")


# ---- Errors ---------------------------------------------------------------

ERROR_TYPES = {
    401: "authentication_error",
    402: "billing_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    503: "overloaded_error",
    504: "timeout_error",
    529: "overloaded_error",
}


def _error_response(status: int, message: str, headers: Any = None) -> JSONResponse:
    headers = dict(headers or {})
    request_id = headers.setdefault("X-Request-ID", uuid.uuid4().hex)
    headers["request-id"] = request_id  # where the Anthropic SDKs look
    kind = ERROR_TYPES.get(status, "api_error" if status >= 500 else "invalid_request_error")
    return JSONResponse(
        {"type": "error", "error": {"type": kind, "message": message}, "request_id": request_id},
        status, headers=headers,
    )


class AnthropicRoute(APIRoute):
    """Renders every failure, including the auth guard's and body validation, as Anthropic does."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except GatewayError as e:
                return _error_response(e.status, e.error["message"], e.headers)
            except HTTPException as e:
                return _error_response(e.status_code, str(e.detail), e.headers)
            except RequestValidationError as e:
                error = e.errors()[0]
                where = ".".join(str(part) for part in error["loc"][1:]) or "body"
                return _error_response(400, f"{where}: {error['msg']}")

        return handle


router = APIRouter(route_class=AnthropicRoute)


# ---- Request --------------------------------------------------------------

class Message(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: Union[str, List[Dict[str, Any]]]


class CountTokensRequest(BaseModel):
    """
    Fields not declared here (thinking, top_k, cache_control, context_management, the effort
    in output_config...) tune the answer and have no counterpart every provider accepts, so
    they are ignored. The ones in NOT_IGNORABLE would change what is being asked for.
    """
    model_config = ConfigDict(extra="allow")

    model: str = Field(max_length=200)
    messages: List[Message] = Field(min_length=1)
    system: Union[str, List[Dict[str, Any]], None] = None
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[Dict[str, Any]] = None
    stop_sequences: Optional[List[str]] = None
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    metadata: Optional[Dict[str, Any]] = None
    output_config: Optional[Dict[str, Any]] = None
    provider: Optional[str] = Field(default=None, max_length=200)  # SwitchBoard's own, as on /v1/chat/completions


class MessagesRequest(CountTokensRequest):
    max_tokens: int = Field(ge=1)
    stream: bool = False


NOT_IGNORABLE = ("mcp_servers", "container", "thread", "inference_geo")
TOOL_CHOICES = {"auto": "auto", "any": "required", "none": "none"}


def _invalid(message: str) -> GatewayError:
    return GatewayError(400, message, "invalid_request_error")


def _need(block: dict, key: str, kind: type = str) -> Any:
    value = block.get(key)
    if not isinstance(value, kind):
        raise _invalid(f"A '{block.get('type')}' block needs a valid '{key}'.")
    return value


def _part(block: dict) -> dict:
    """A text or image block as an OpenAI content part."""
    kind = block.get("type")
    if kind == "text":
        return {"type": "text", "text": _need(block, "text")}
    if kind == "image":
        source = _need(block, "source", dict)
        if source.get("type") == "base64":
            url = f"data:{_need(source, 'media_type')};base64,{_need(source, 'data')}"
        elif source.get("type") == "url":
            url = _need(source, "url")
        else:
            raise _invalid(f"Image source type '{source.get('type')}' is not supported.")
        return {"type": "image_url", "image_url": {"url": url}}
    raise _invalid(f"Content block type '{kind}' is not supported by this gateway.")


def _parts(content: Any) -> List[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list) or not all(isinstance(b, dict) for b in content):
        raise _invalid("Content must be a string or a list of blocks.")
    return [_part(block) for block in content]


def _content(parts: List[dict]) -> Union[str, List[dict]]:
    """Plain text as one string, which every provider (and the response cache) takes."""
    if all(part["type"] == "text" for part in parts):
        return "\n\n".join(part["text"] for part in parts)
    return parts


# Gemini rejects a tool call that comes back without the signature it attached to it, and
# a tool_use block has nowhere to put one. Clients echo the id, so it travels in there.
EXTRA_MARK = "__extra__"


def _pack_id(call: dict) -> str:
    call_id = call.get("id") or f"call_{uuid.uuid4().hex[:24]}"
    if not call.get("extra_content"):
        return call_id
    extra = base64.urlsafe_b64encode(json.dumps(call["extra_content"]).encode()).decode()
    return f"{call_id}{EXTRA_MARK}{extra}"


def _unpack_id(packed: str) -> dict:
    call_id, _, extra = packed.partition(EXTRA_MARK)
    if not extra:
        return {"id": packed}
    try:
        return {"id": call_id, "extra_content": json.loads(base64.urlsafe_b64decode(extra))}
    except ValueError:
        return {"id": packed}


def _user_messages(content: List[dict]) -> List[dict]:
    """
    OpenAI wants each tool result in a message of its own, directly after the call, and
    takes only text there. Images a tool returned move to the user message that follows.
    """
    results, rest = [], []
    for block in content:
        if block.get("type") != "tool_result":
            rest.append(_part(block))
            continue
        call_id = _unpack_id(_need(block, "tool_use_id"))["id"]
        parts = _parts(block.get("content") or "")
        images = [part for part in parts if part["type"] != "text"]
        text = _content([part for part in parts if part["type"] == "text"])
        if images:
            text = f"{text}\n\n[{len(images)} image(s) in the next user message]".strip()
            rest += [{"type": "text", "text": f"Images returned by tool call {call_id}:"}, *images]
        if block.get("is_error"):  # OpenAI has no field for it
            text = f"Error: {text or 'the tool call failed'}"
        results.append({"role": "tool", "tool_call_id": call_id, "content": text})
    if rest or not results:
        results.append({"role": "user", "content": _content(rest)})
    return results


def _assistant_messages(content: List[dict]) -> List[dict]:
    text, calls = [], []
    for block in content:
        kind = block.get("type")
        if kind in ("thinking", "redacted_thinking"):
            continue  # only the model that wrote it can read it
        if kind == "tool_use":
            arguments = json.dumps(_need(block, "input", dict))
            calls.append({
                **_unpack_id(_need(block, "id")),
                "type": "function",
                "function": {"name": _need(block, "name"), "arguments": arguments},
            })
        elif kind == "text":
            text.append(_need(block, "text"))
        else:
            raise _invalid(f"Content block type '{kind}' is not supported in assistant messages.")
    if not text and not calls:
        return []
    message = {"role": "assistant", "content": "".join(text) or None}
    return [{**message, "tool_calls": calls} if calls else message]


def _tool(tool: dict) -> dict:
    if tool.get("type") not in (None, "custom"):
        raise _invalid(
            f"Tool type '{tool['type']}' exists only in Anthropic's own API. "
            "This gateway supports tools you define with an input_schema."
        )
    if not isinstance(tool.get("name"), str) or not isinstance(tool.get("input_schema"), dict):
        raise _invalid("A tool needs a 'name' and an 'input_schema'.")
    function = {"name": tool["name"], "parameters": tool["input_schema"]}
    if tool.get("description"):
        function["description"] = tool["description"]
    return {"type": "function", "function": function}


def _chat_request(body: CountTokensRequest) -> ChatCompletionRequest:
    for name in NOT_IGNORABLE:
        if body.model_extra.get(name):
            raise _invalid(f"{name}: not supported by this gateway.")

    messages: List[dict] = []
    if system := _content(_parts(body.system or "")):
        messages.append({"role": "system", "content": system})
    for message in body.messages:
        if isinstance(message.content, str) or message.role == "system":
            content = _content(_parts(message.content))
            messages.append({"role": message.role, "content": content})
        elif message.role == "user":
            messages += _user_messages(message.content)
        else:
            messages += _assistant_messages(message.content)

    # Only what the caller set: adapters forward every field that is present.
    # ponytail: OpenAI's own newest models want max_completion_tokens. max_tokens is what
    # nearly every other compatible server knows; choose per provider if that matters.
    params: dict = {
        "max_tokens": getattr(body, "max_tokens", None),
        "temperature": body.temperature,
        "top_p": body.top_p,
        "stop": body.stop_sequences or None,
        "provider": body.provider,
    }
    if user := (body.metadata or {}).get("user_id"):
        user = str(user)
        # OpenAI allows 64 characters; Claude Code sends more.
        params["user"] = user if len(user) <= 64 else hashlib.sha256(user.encode()).hexdigest()
    if body.tools:
        params["tools"] = [_tool(tool) for tool in body.tools]
    if choice := body.tool_choice:
        kind = choice.get("type")
        if kind == "tool":
            params["tool_choice"] = {
                "type": "function", "function": {"name": _need(choice, "name")}}
        elif kind not in TOOL_CHOICES:
            raise _invalid(f"tool_choice: unknown type '{kind}'.")
        elif body.tools or kind == "any":  # OpenAI rejects the others without tools
            params["tool_choice"] = TOOL_CHOICES[kind]
        if body.tools and choice.get("disable_parallel_tool_use"):
            params["parallel_tool_calls"] = False
    # Unlike the effort next to it, a schema is a promise about the answer's shape.
    if output_format := (body.output_config or {}).get("format"):
        if not isinstance(output_format, dict) or output_format.get("type") != "json_schema":
            raise _invalid("output_config.format: only type 'json_schema' is supported.")
        params["response_format"] = {"type": "json_schema", "json_schema": {
            "name": "output", "strict": True, "schema": _need(output_format, "schema", dict)}}
    if getattr(body, "stream", False):
        params |= {"stream": True, "stream_options": {"include_usage": True}}
    return ChatCompletionRequest(
        model=body.model, messages=messages,
        **{name: value for name, value in params.items() if value is not None},
    )


# ---- Response -------------------------------------------------------------

def _text(content: Any) -> str:
    """Some providers answer with content parts, reasoning among them."""
    if isinstance(content, list):
        return "".join(p.get("text") or "" for p in content if p.get("type") == "text")
    return content or ""


def _stop_reason(finish_reason: Optional[str], has_tools: bool) -> str:
    if finish_reason == "length":
        return "max_tokens"
    if finish_reason == "content_filter":
        return "refusal"
    # Not finish_reason: some providers say "stop" after calling tools, and a client
    # runs them only if it is told to.
    return "tool_use" if has_tools else "end_turn"


def _usage(usage: dict) -> dict:
    # OpenAI's prompt_tokens includes cached input; Anthropic's input_tokens does not.
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    return {
        "input_tokens": max((usage.get("prompt_tokens") or 0) - cached, 0),
        "output_tokens": usage.get("completion_tokens") or 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": cached,
    }


def _message(model: str, content: List[dict], stop_reason: Optional[str], usage: dict) -> dict:
    return {
        "id": f"msg_{uuid.uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,  # OpenAI does not say which one was hit
        "usage": _usage(usage),
    }


def _response_body(response) -> dict:
    choice = response.choices[0] if response.choices else None
    if choice is None:
        raise GatewayError(502, "The provider returned no answer.", "upstream_error")
    content: List[dict] = []
    if text := _text(choice.message.content):
        content.append({"type": "text", "text": text})
    for call in choice.message.tool_calls or []:
        function = call.get("function") or {}
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except ValueError:
            arguments = None
        if not isinstance(arguments, dict):
            if choice.finish_reason == "length":
                continue  # cut off half-way: there is no call to run
            raise GatewayError(
                502, "The provider returned a tool call with invalid JSON.", "upstream_error")
        content.append({"type": "tool_use", "id": _pack_id(call),
                        "name": function.get("name") or "", "input": arguments})
    has_tools = any(block["type"] == "tool_use" for block in content)
    stop_reason = _stop_reason(choice.finish_reason, has_tools)
    return _message(response.model, content, stop_reason, response.usage.model_dump())


# ---- Stream ---------------------------------------------------------------

def _event(kind: str, **data) -> str:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n"


class _Blocks:
    """
    Turns OpenAI deltas into content blocks, of which only one may be open at a time.

    The first tool call is streamed live. OpenAI may interleave the arguments of parallel
    calls and never says when one is complete, so whatever comes after the first call is
    held back until the answer ends.
    """

    def __init__(self):
        self._index = -1
        self._open: Optional[dict] = None  # the block being streamed
        self._held: List[dict] = []
        self._calls: Dict[Any, dict] = {}  # the latest call at each OpenAI index
        self.has_tools = False

    def text(self, text: str) -> str:
        last = self._held[-1] if self._held else self._open
        if last is None or last["type"] != "text":
            last = {"type": "text", "pending": ""}
            return self._add(last, text)
        return self._append(last, text)

    def tool_call(self, delta: dict) -> str:
        function = delta.get("function") or {}
        arguments = function.get("arguments") or ""
        call = self._calls.get(delta.get("index"))
        # A new id at a known index is a new call: Gemini numbers parallel calls all 0.
        if call and delta.get("id") in (None, "", call["call_id"]):
            return self._append(call, arguments)
        self.has_tools = True
        call = {"type": "tool_use", "pending": "", "call_id": delta.get("id"),
                "id": _pack_id(delta), "name": function.get("name") or ""}
        self._calls[delta.get("index")] = call
        return self._add(call, arguments)

    def finish(self) -> str:
        out = self._close()
        for block in self._held:
            out += self._start(block) + self._close()
        return out

    def _add(self, block: dict, value: str) -> str:
        block["pending"] = value
        if self._open and self._open["type"] == "tool_use":
            self._held.append(block)
            return ""
        return self._close() + self._start(block)

    def _append(self, block: dict, value: str) -> str:
        if block is self._open:
            return self._delta(block, value)
        block["pending"] += value
        return ""

    def _start(self, block: dict) -> str:
        self._index += 1
        self._open = block
        if block["type"] == "text":
            start = {"type": "text", "text": ""}
        else:
            start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
        return (_event("content_block_start", index=self._index, content_block=start)
                + self._delta(block, block["pending"]))

    def _delta(self, block: dict, value: str) -> str:
        if not value:
            return ""
        if block["type"] == "text":
            delta = {"type": "text_delta", "text": value}
        else:
            delta = {"type": "input_json_delta", "partial_json": value}
        return _event("content_block_delta", index=self._index, delta=delta)

    def _close(self) -> str:
        if not self._open:
            return ""
        self._open = None
        return _event("content_block_stop", index=self._index)


async def _events(chunks: ChunkStream, model: str, request_id: str) -> AsyncIterator[str]:
    """
    A failure after the first chunk becomes an `error` event, never followed by
    message_stop: a reply that was cut off must not look like one that finished.
    """
    blocks = _Blocks()
    started, finish_reason, usage = False, None, {}
    try:
        async for chunk in chunks:
            if not started:
                started = True
                # Token counts arrive last, in message_delta.
                message = _message(chunk.get("model") or model, [], None, {})
                yield _event("message_start", message=message)
            usage = chunk.get("usage") or usage
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                if text := _text(delta.get("content")):
                    if out := blocks.text(text):
                        yield out
                for call in delta.get("tool_calls") or []:
                    if out := blocks.tool_call(call):
                        yield out
                finish_reason = choice.get("finish_reason") or finish_reason
        if out := blocks.finish():
            yield out
        stop_reason = _stop_reason(finish_reason, blocks.has_tools)
        yield _event("message_delta", usage=_usage(usage),
                     delta={"stop_reason": stop_reason, "stop_sequence": None})
        yield _event("message_stop")
    except Exception as e:
        logger.error("Provider stream failed after it started: %r", e)
        message = f"The provider's stream failed before it finished: {redact(str(e) or repr(e))}"
        yield _event("error", error={"type": "api_error", "message": message},
                     request_id=request_id)


# ---- Endpoints ------------------------------------------------------------

@router.post("/v1/messages")
async def create_message(
    body: MessagesRequest, http_request: Request, caller: Caller = Depends(require_client)
) -> Response:
    result = await complete(_chat_request(body), caller, http_request, "/v1/messages")
    request_id = result.headers["request-id"] = result.headers["X-Request-ID"]
    if result.stream:
        return EventStreamResponse(_events(result.stream, body.model, request_id), result)
    try:
        return JSONResponse(_response_body(result.response), headers=result.headers)
    except GatewayError as e:
        e.headers |= result.headers
        raise


IMAGE_CHARS = 6000  # about 1,500 tokens, a typical image


@router.post("/v1/messages/count_tokens")
async def count_tokens(
    body: CountTokensRequest, caller: Caller = Depends(require_client)
) -> dict:
    # ponytail: an estimate, about 4 characters per token, too low for code and non-Latin
    # text. Ask the target provider's own counter if anyone needs a real number.
    request = _chat_request(body)
    chars = len(json.dumps(request.tools)) if request.tools else 0
    for message in request.messages:
        parts = message.content if isinstance(message.content, list) else [
            {"type": "text", "text": message.content or ""}]
        chars += sum(len(p["text"]) if p["type"] == "text" else IMAGE_CHARS for p in parts)
        chars += sum(len(json.dumps(call["function"])) for call in message.tool_calls or [])
    return {"input_tokens": max(chars // 4, 1)}
