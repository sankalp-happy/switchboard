"""
OpenAI-compatible POST /v1/responses, served by any provider.

    Responses request ─► ChatCompletionRequest ─► complete() ─► Response / events

Stateless: nothing is stored, so every request must carry its whole conversation. What would
need stored state, or a tool that only OpenAI hosts, is refused rather than ignored.
"""

import itertools
import json
import logging
import time
import uuid
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional, Tuple, Union

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from core.request_log import redact
from core.schemas import ChatCompletionRequest
from gateway import limits
from gateway.auth import Caller, require_client
from gateway.completions import ChunkStream, EventStreamResponse, complete
from gateway.errors import GatewayError
from gateway.messages import _content, _event, _pack_id, _text, _unpack_id

logger = logging.getLogger("switchboard.responses")


# ---- Errors ---------------------------------------------------------------

# What a parameter is called here, for errors about the translated request.
PARAM_NAMES = {
    "messages": "input",
    "max_tokens": "max_output_tokens",
    "response_format": "text.format",
    "reasoning_effort": "reasoning.effort",
}


class ResponsesRoute(APIRoute):
    """Renders every failure, including the auth guard's and body validation, as OpenAI does."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except GatewayError as e:
                error = e
                if param := error.error.get("param"):
                    error.error["param"] = PARAM_NAMES.get(param, param)
            except HTTPException as e:
                kind = "server_error" if e.status_code >= 500 else "invalid_request_error"
                error = GatewayError(e.status_code, str(e.detail), kind, dict(e.headers or {}))
            except RequestValidationError as e:
                problem = e.errors()[0]
                where = problem["loc"][1] if len(problem["loc"]) > 1 else None
                param = where if isinstance(where, str) else None
                error = _refusal(param, f"{param or 'body'}: {problem['msg']}")
            error.headers.setdefault("X-Request-ID", uuid.uuid4().hex)
            return error.response()

        return handle


router = APIRouter(route_class=ResponsesRoute)


def _refusal(param: Optional[str], message: str) -> GatewayError:
    return GatewayError(400, message, "invalid_request_error", param=param)


# ---- Request --------------------------------------------------------------

class ResponsesRequest(BaseModel):
    """
    Fields that are not declared only tune the answer or how OpenAI bills and stores it, so
    they are ignored. The ones in NOT_IGNORABLE would change what is being asked for.
    """
    model_config = ConfigDict(extra="allow")

    model: str = Field(max_length=200)
    input: Union[str, List[Dict[str, Any]]]
    instructions: Optional[str] = None
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Union[str, Dict[str, Any], None] = None
    parallel_tool_calls: Optional[bool] = None
    text: Optional[Dict[str, Any]] = None
    reasoning: Optional[Dict[str, Any]] = None
    max_output_tokens: Optional[int] = Field(default=None, ge=1)
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    metadata: Optional[Dict[str, Any]] = None
    user: Optional[str] = None
    stream: Optional[bool] = False
    provider: Optional[str] = Field(default=None, max_length=200)  # SwitchBoard's own, as on /v1/chat/completions


NO_STATE = "this gateway stores no responses. Send the whole conversation in 'input'."
NOT_IGNORABLE = {
    "previous_response_id": NO_STATE,
    "conversation": NO_STATE,
    "background": "this gateway stores no responses, so none could be fetched later.",
    "prompt": "prompt templates are stored at OpenAI. Send the text itself.",
    "moderation": "not supported by this gateway.",
    "top_logprobs": "not supported by this gateway.",
}


def _need(data: dict, key: str, where: str, kind: type = str) -> Any:
    value = data.get(key)
    if not isinstance(value, kind):
        raise _refusal(f"{where}.{key}", f"{where} needs a valid '{key}'.")
    return value


def _parts(content: Any, where: str) -> List[dict]:
    """Responses content as Chat Completions content parts."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list) or not all(isinstance(part, dict) for part in content):
        raise _refusal(where, f"{where} must be a string or a list of content parts.")
    parts = []
    for i, part in enumerate(content):
        at, kind = f"{where}[{i}]", part.get("type")
        if kind in ("input_text", "output_text"):
            parts.append({"type": "text", "text": _need(part, "text", at)})
        elif kind == "refusal":
            parts.append({"type": "text", "text": _need(part, "refusal", at)})
        elif kind == "input_image":
            if part.get("file_id"):
                raise _refusal(f"{at}.file_id", "This gateway stores no files. Use 'image_url'.")
            image = {"url": _need(part, "image_url", at)}
            if part.get("detail") in ("low", "high"):  # the others are not known everywhere
                image["detail"] = part["detail"]
            parts.append({"type": "image_url", "image_url": image})
        else:
            raise _refusal(f"{at}.type", f"Content type '{kind}' is not supported by this gateway.")
    return parts


def _messages(items: List[dict]) -> List[dict]:
    """
    Input items as chat messages. One chat message holds an assistant's text together with
    its calls, and the results must follow it directly, as text only. So images that tools
    returned wait in `images` for the user message after the last result.
    """
    messages: List[dict] = []
    images: List[dict] = []

    def flush() -> None:
        if images:
            messages.append({"role": "user", "content": images.copy()})
            images.clear()

    for i, item in enumerate(items):
        where = f"input[{i}]"
        kind = item.get("type") or ("message" if "role" in item else "item_reference")
        if kind == "reasoning":
            continue  # only the model that wrote it can read it
        if kind == "function_call_output":
            call_id = _unpack_id(_need(item, "call_id", where))["id"]
            parts = _parts(item.get("output"), f"{where}.output")
            text = _content([part for part in parts if part["type"] == "text"])
            if found := [part for part in parts if part["type"] != "text"]:
                text = f"{text}\n\n[{len(found)} image(s) in the next user message]".strip()
                images += [
                    {"type": "text", "text": f"Images returned by tool call {call_id}:"}, *found]
            messages.append({"role": "tool", "tool_call_id": call_id, "content": text})
            continue
        flush()
        last = messages[-1] if messages else {}
        if kind == "function_call":
            if last.get("role") != "assistant":
                last = {"role": "assistant", "content": None}
                messages.append(last)
            last.setdefault("tool_calls", []).append({
                **_unpack_id(_need(item, "call_id", where)),
                "type": "function",
                "function": {"name": _need(item, "name", where),
                             "arguments": _need(item, "arguments", where) or "{}"},
            })
        elif kind == "message":
            role = item.get("role")
            if role not in ("user", "assistant", "system", "developer"):
                raise _refusal(f"{where}.role", f"Role '{role}' is not supported.")
            parts = _parts(item.get("content"), f"{where}.content")
            if role != "assistant":
                # Every provider knows "system"; "developer" is OpenAI's newer name for it.
                role = "system" if role == "developer" else role
                messages.append({"role": role, "content": _content(parts)})
                continue
            if any(part["type"] != "text" for part in parts):
                raise _refusal(f"{where}.content", "Assistant messages can only hold text.")
            text = "".join(part["text"] for part in parts)
            if last.get("tool_calls"):  # it spoke after calling
                last["content"] = (last["content"] or "") + text
            else:
                messages.append({"role": "assistant", "content": text})
        else:
            raise _refusal(f"{where}.type", f"Input items of type '{kind}' are not supported "
                           "by this gateway, which has no hosted tools and stores nothing.")
    flush()
    return messages


def _tool(tool: dict, where: str) -> dict:
    if tool.get("type") != "function":
        raise _refusal(
            f"{where}.type", f"Tool type '{tool.get('type')}' is not supported by this gateway. "
            "Only tools of type 'function', which you run yourself, are.")
    _need(tool, "name", where)
    fields = ("name", "description", "parameters", "strict")
    return {"type": "function",
            "function": {k: tool[k] for k in fields if tool.get(k) is not None}}


def _response_format(text: dict) -> Optional[dict]:
    where = "text.format"
    output_format = text.get("format") or {"type": "text"}
    kind = output_format.get("type") if isinstance(output_format, dict) else None
    if kind == "text":
        return None
    if kind == "json_object":
        return {"type": "json_object"}
    if kind != "json_schema":
        raise _refusal(where, f"{where}: use type 'text', 'json_object' or 'json_schema'.")
    _need(output_format, "name", where)
    _need(output_format, "schema", where, dict)
    fields = ("name", "description", "schema", "strict")
    return {"type": "json_schema", "json_schema": {
        k: output_format[k] for k in fields if output_format.get(k) is not None}}


def _chat_request(body: ResponsesRequest) -> ChatCompletionRequest:
    for name, reason in NOT_IGNORABLE.items():
        if body.model_extra.get(name):
            raise _refusal(name, f"{name}: {reason}")

    items = body.input
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    messages = _messages(items)
    if not messages:
        raise _refusal("input", "input: must hold at least one message.")
    if body.instructions:
        messages.insert(0, {"role": "system", "content": body.instructions})

    # Only what the caller set: adapters forward every field that is present. `metadata` is
    # for OpenAI's store, and some providers reject it.
    # ponytail: max_tokens as in gateway/messages.py, though OpenAI's own reasoning models
    # want max_completion_tokens; choose per provider if that matters.
    params: dict = {
        "max_tokens": body.max_output_tokens,
        "temperature": body.temperature,
        "top_p": body.top_p,
        "user": body.user,
        "provider": body.provider,
        "reasoning_effort": (body.reasoning or {}).get("effort"),
        "response_format": _response_format(body.text or {}),
    }
    if body.tools:
        params["tools"] = [_tool(tool, f"tools[{i}]") for i, tool in enumerate(body.tools)]
        params["parallel_tool_calls"] = body.parallel_tool_calls
    choice = body.tool_choice
    if isinstance(choice, dict):
        if choice.get("type") != "function":
            raise _refusal("tool_choice", f"tool_choice: type '{choice.get('type')}' is not "
                           "supported by this gateway.")
        params["tool_choice"] = {
            "type": "function", "function": {"name": _need(choice, "name", "tool_choice")}}
    elif choice not in (None, "auto", "none", "required"):
        raise _refusal("tool_choice", "tool_choice: use 'auto', 'none', 'required' or a function.")
    elif body.tools or choice == "required":  # OpenAI rejects the others without tools
        params["tool_choice"] = choice
    if body.stream:
        params |= {"stream": True, "stream_options": {"include_usage": True}}
    return ChatCompletionRequest(
        model=body.model, messages=messages,
        **{name: value for name, value in params.items() if value is not None},
    )


# ---- Response -------------------------------------------------------------

INCOMPLETE_REASONS = {"length": "max_output_tokens", "content_filter": "content_filter"}


def _base(body: ResponsesRequest, model: str) -> dict:
    """A response that has only begun."""
    return {
        "id": f"resp_{uuid.uuid4().hex}",
        "object": "response",
        "created_at": int(time.time()),
        "completed_at": None,
        "status": "in_progress",
        "error": None,
        "incomplete_details": None,
        "model": model,
        "output": [],
        "usage": None,
        "background": False,
        "instructions": body.instructions,
        "max_output_tokens": body.max_output_tokens,
        "metadata": body.metadata or {},
        "parallel_tool_calls": body.parallel_tool_calls is not False,
        "previous_response_id": None,
        "reasoning": body.reasoning,
        "store": False,  # whatever was asked for
        "temperature": body.temperature,
        "text": {"format": {"type": "text"}, **(body.text or {})},
        "tool_choice": body.tool_choice or "auto",
        "tools": body.tools or [],
        "top_p": body.top_p,
        "truncation": "disabled",
        "user": body.user,
    }


def _usage(usage: dict) -> dict:
    prompt, completion = usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0
    read = usage.get("prompt_tokens_details") or {}
    written = usage.get("completion_tokens_details") or {}
    return {
        "input_tokens": prompt,
        "input_tokens_details": {
            "cached_tokens": read.get("cached_tokens") or 0,
            "cache_write_tokens": read.get("cache_write_tokens") or 0,
        },
        "output_tokens": completion,
        "output_tokens_details": {"reasoning_tokens": written.get("reasoning_tokens") or 0},
        "total_tokens": usage.get("total_tokens") or prompt + completion,
    }


def _finished(base: dict, items: List[dict], finish_reason: Optional[str], usage: dict) -> dict:
    reason = INCOMPLETE_REASONS.get(finish_reason)
    return base | {
        "status": "incomplete" if reason else "completed",
        "incomplete_details": {"reason": reason} if reason else None,
        "completed_at": None if reason else int(time.time()),
        "output": items,
        "usage": _usage(usage),
    }


def _is_object(arguments: str) -> bool:
    try:
        return isinstance(json.loads(arguments), dict)
    except ValueError:
        return False


Events = Iterator[Tuple[str, dict]]


class _Output:
    """
    Builds the output items from OpenAI deltas, and yields the events that tell of each
    step. An event refers to the live item, so it must be serialized before the next one.

    A provider may interleave parallel calls and never says when one is complete, so calls
    stay open until the answer ends. Every event names its item, so clients can tell.
    """

    def __init__(self):
        self.items: List[dict] = []
        self._message: Optional[dict] = None  # the one being written, always the last item
        self._calls: Dict[Any, Tuple[Any, dict]] = {}  # the latest at each index, with its id

    def add(self, delta: dict) -> Events:
        """`delta` may also be a whole message."""
        yield from self._text("output_text", "text", _text(delta.get("content")))
        yield from self._text("refusal", "refusal", delta.get("refusal"))
        for call in delta.get("tool_calls") or []:
            yield from self._call(call)

    def finish(self, finish_reason: Optional[str]) -> Events:
        cut_off = finish_reason in INCOMPLETE_REASONS
        yield from self._close_message("incomplete" if cut_off else "completed")
        for index, item in enumerate(self.items):
            if item["type"] != "function_call":
                continue
            where = {"item_id": item["id"], "output_index": index}
            if not item["arguments"] and not cut_off:  # callers parse it
                item["arguments"] = "{}"
                yield "response.function_call_arguments.delta", {**where, "delta": "{}"}
            # Cut off half-way, there is no call to run.
            if cut_off and not _is_object(item["arguments"]):
                item["status"] = "incomplete"
            else:
                item["status"] = "completed"
                yield "response.function_call_arguments.done", {
                    **where, "arguments": item["arguments"]}
            yield "response.output_item.done", {"output_index": index, "item": item}

    def abandon(self) -> None:
        for item in self.items:
            if item["status"] == "in_progress":
                item["status"] = "incomplete"

    def _start(self, item: dict) -> Events:
        self.items.append(item)
        yield "response.output_item.added", {"output_index": len(self.items) - 1, "item": item}

    def _where(self) -> dict:
        return {"item_id": self._message["id"], "output_index": len(self.items) - 1,
                "content_index": 0}

    def _text(self, kind: str, key: str, value: Optional[str]) -> Events:
        if not value:
            return
        logprobs = {"logprobs": []} if kind == "output_text" else {}
        if not self._message or self._message["content"][0]["type"] != kind:
            yield from self._close_message("completed")
            item = {"id": f"msg_{uuid.uuid4().hex}", "type": "message", "status": "in_progress",
                    "role": "assistant", "content": []}
            yield from self._start(item)
            part = {"type": kind, key: ""}
            if kind == "output_text":
                part |= {"annotations": [], "logprobs": []}
            item["content"].append(part)
            self._message = item
            yield "response.content_part.added", {**self._where(), "part": part}
        self._message["content"][0][key] += value
        yield f"response.{kind}.delta", {**self._where(), "delta": value, **logprobs}

    def _close_message(self, status: str) -> Events:
        item = self._message
        if not item:
            return
        where, part = self._where(), item["content"][0]
        self._message, item["status"] = None, status
        if part["type"] == "refusal":
            yield "response.refusal.done", {**where, "refusal": part["refusal"]}
        else:
            yield "response.output_text.done", {**where, "text": part["text"], "logprobs": []}
        yield "response.content_part.done", {**where, "part": part}
        yield "response.output_item.done", {"output_index": where["output_index"], "item": item}

    def _call(self, delta: dict) -> Events:
        function = delta.get("function") or {}
        known_id, item = self._calls.get(delta.get("index"), (None, None))
        # A new id at a known index is a new call: Gemini numbers parallel calls all 0.
        if not item or delta.get("id") not in (None, "", known_id):
            yield from self._close_message("completed")
            item = {"id": f"fc_{uuid.uuid4().hex}", "type": "function_call",
                    "status": "in_progress", "call_id": _pack_id(delta),
                    "name": function.get("name") or "", "arguments": ""}
            self._calls[delta.get("index")] = (delta.get("id"), item)
            yield from self._start(item)
        if arguments := function.get("arguments"):
            item["arguments"] += arguments
            index = next(i for i, other in enumerate(self.items) if other is item)
            yield "response.function_call_arguments.delta", {
                "item_id": item["id"], "output_index": index, "delta": arguments}


def _response_body(body: ResponsesRequest, response) -> dict:
    choice = response.choices[0] if response.choices else None
    if choice is None:
        raise GatewayError(502, "The provider returned no answer.", "upstream_error")
    message = choice.message.model_dump()
    # Whole calls: each is one of its own, whether or not it has an index.
    message["tool_calls"] = [
        {**call, "index": i} for i, call in enumerate(message.get("tool_calls") or [])]
    output = _Output()
    for _ in itertools.chain(output.add(message), output.finish(choice.finish_reason)):
        pass
    return _finished(_base(body, response.model), output.items, choice.finish_reason,
                     response.usage.model_dump())


async def _events(chunks: ChunkStream, body: ResponsesRequest) -> AsyncIterator[str]:
    """
    Ends with response.completed, or response.incomplete if the provider stopped early. A
    failure after the first chunk becomes response.failed: a reply that was cut off must not
    look like one that finished.
    """
    numbers = itertools.count()

    def event(kind: str, data: dict) -> str:
        return _event(kind, sequence_number=next(numbers), **data)

    base, output = _base(body, body.model), _Output()
    started, finish_reason, usage = False, None, {}
    try:
        async for chunk in chunks:
            if not started:
                started = True
                base["model"] = chunk.get("model") or body.model
                yield event("response.created", {"response": base})
                yield event("response.in_progress", {"response": base})
            usage = chunk.get("usage") or usage
            for choice in chunk.get("choices") or []:
                for step in output.add(choice.get("delta") or {}):
                    yield event(*step)
                finish_reason = choice.get("finish_reason") or finish_reason
        for step in output.finish(finish_reason):
            yield event(*step)
        response = _finished(base, output.items, finish_reason, usage)
        yield event(f"response.{response['status']}", {"response": response})
    except Exception as e:
        logger.error("Provider stream failed after it started: %r", e)
        message = f"The provider's stream failed before it finished: {redact(str(e) or repr(e))}"
        output.abandon()
        yield event("response.failed", {"response": base | {
            "status": "failed", "output": output.items,
            "error": {"code": "server_error", "message": message}}})


# ---- Endpoint -------------------------------------------------------------

@router.post("/v1/responses")
async def create_response(
    body: ResponsesRequest, http_request: Request, caller: Caller = Depends(require_client)
) -> Response:
    limits.check_steering(caller, body.model_extra or {})
    result = await complete(_chat_request(body), caller, http_request, "/v1/responses")
    if result.stream:
        return EventStreamResponse(_events(result.stream, body), result)
    try:
        return JSONResponse(_response_body(body, result.response), headers=result.headers)
    except GatewayError as e:
        e.headers |= result.headers
        raise
