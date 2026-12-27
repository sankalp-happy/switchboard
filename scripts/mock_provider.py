"""
A pretend OpenAI-compatible provider, for trying SwitchBoard without a paid key.

    python scripts/mock_provider.py                       # http://127.0.0.1:9000/v1
    python scripts/mock_provider.py --latency-ms 300 --error-rate 0.1 --rate-limit-rate 0.2

Then add it to a gateway on this machine. Any API key and any model name will do:

    curl localhost:8000/admin/providers -H "Authorization: Bearer $ADMIN_TOKEN" \
        -H 'Content-Type: application/json' \
        -d '{"name": "mock", "base_url": "http://127.0.0.1:9000/v1"}'
    curl localhost:8000/admin/keys -H "Authorization: Bearer $ADMIN_TOKEN" \
        -H 'Content-Type: application/json' -d '{"provider": "mock", "api_key": "anything"}'

A gateway in Docker needs `--host 0.0.0.0` here, and http://host.docker.internal:9000/v1 as
the URL there (Docker Desktop has that name; on Linux use the host's address).

Answers repeat the last user message. If the request has tools, the answer is a call to one.
"""

import argparse
import asyncio
import json
import math
import random
import time
import uuid
import zlib

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

MODELS = ["mock-small", "mock-large", "mock-embedding"]
EXAMPLES = {"string": "example", "integer": 1, "number": 1.5, "boolean": True, "array": [], "object": {}}


def _error(status: int, message: str, kind: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": kind}}, status, headers)


def _text(content) -> str:
    if isinstance(content, list):
        return " ".join(part.get("text") or "" for part in content)
    return content or ""


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _tool_call(body: dict) -> dict | None:
    """A call to the tool that was asked for, else the first, unless it was just answered."""
    choice = body.get("tool_choice")
    if not body.get("tools") or choice == "none" or body["messages"][-1].get("role") == "tool":
        return None
    functions = {tool["function"]["name"]: tool["function"] for tool in body["tools"]}
    name = choice["function"]["name"] if isinstance(choice, dict) else next(iter(functions))
    schema = functions[name].get("parameters") or {}
    arguments = {
        key: spec["enum"][0] if spec.get("enum") else EXAMPLES.get(spec.get("type"), "example")
        for key, spec in (schema.get("properties") or {}).items()
        if key in (schema.get("required") or [])
    }
    return {"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


def _embedding(text: str, dimensions: int) -> list[float]:
    """Words hashed into a unit vector, so texts that share words are similar."""
    vector = [0.0] * dimensions
    for word in text.lower().split() or [""]:
        vector[zlib.crc32(word.encode()) % dimensions] += 1
    length = math.hypot(*vector)
    return [value / length for value in vector]


def create_app(latency_ms: float = 0, chunk_delay_ms: float = 0,
               error_rate: float = 0, rate_limit_rate: float = 0) -> FastAPI:
    app = FastAPI(title="Mock provider")

    async def read(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400, "The body must be a JSON object")
        return body

    async def misbehave() -> JSONResponse | None:
        await asyncio.sleep(latency_ms / 1000)
        if random.random() < rate_limit_rate:
            return _error(429, "Mock rate limit", "rate_limit_error", {
                "retry-after": "2",
                "x-ratelimit-remaining-tokens": "0",
                "x-ratelimit-reset-tokens": "2s",
            })
        if random.random() < error_rate:
            return _error(500, "Mock server error", "server_error")
        return None

    @app.exception_handler(HTTPException)
    async def bad_request(_request, e: HTTPException):
        return _error(e.status_code, e.detail, "invalid_request_error")

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": name, "object": "model", "created": 0, "owned_by": "mock"} for name in MODELS
        ]}

    @app.post("/v1/embeddings")
    async def embeddings(request: Request):
        body = await read(request)
        if failure := await misbehave():
            return failure
        texts = body.get("input")
        texts = [texts] if isinstance(texts, str) else texts
        dimensions = body.get("dimensions") or 256
        if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
            raise HTTPException(400, "'input' must be a string or a list of strings")
        if not isinstance(dimensions, int) or not 1 <= dimensions <= 4096:
            raise HTTPException(400, "'dimensions' must be from 1 to 4096")
        tokens = sum(map(_tokens, texts))
        return {
            "object": "list",
            "model": body.get("model"),
            "data": [{"object": "embedding", "index": i, "embedding": _embedding(t, dimensions)}
                     for i, t in enumerate(texts)],
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
        }

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await read(request)
        messages = body.get("messages")
        if not body.get("model") or not isinstance(messages, list) or not messages:
            raise HTTPException(400, "'model' and 'messages' are required")
        if failure := await misbehave():
            return failure

        try:
            asked = [_text(m.get("content")) for m in messages if m.get("role") == "user"]
            call = _tool_call(body)
        except (AttributeError, KeyError, TypeError, StopIteration) as e:
            raise HTTPException(400, f"Malformed messages or tools: {e!r}") from e
        reply = f"Mock reply to: {asked[-1] if asked else '(no user message)'}"
        prompt = _tokens(json.dumps(messages))
        completion = _tokens(json.dumps(call) if call else reply)
        usage = {"prompt_tokens": prompt, "completion_tokens": completion,
                 "total_tokens": prompt + completion}
        finish = "tool_calls" if call else "stop"
        choices = range(body.get("n") or 1)
        base = {"id": f"chatcmpl-{uuid.uuid4().hex}", "created": int(time.time()),
                "model": body["model"]}
        # Real providers send these, and the gateway stores them.
        headers = {"x-ratelimit-remaining-tokens": "100000", "x-ratelimit-reset-tokens": "1s"}

        if not body.get("stream"):
            message = {"role": "assistant", "content": None if call else reply}
            if call:
                message["tool_calls"] = [call]
            return JSONResponse({**base, "object": "chat.completion", "usage": usage, "choices": [
                {"index": i, "message": message, "finish_reason": finish} for i in choices
            ]}, headers=headers)

        def event(choices: list, **extra) -> str:
            chunk = {**base, "object": "chat.completion.chunk", "choices": choices, **extra}
            return f"data: {json.dumps(chunk)}\n\n"

        def deltas() -> list[dict]:
            if not call:
                return [{"content": word} for word in reply.replace(" ", " \0").split("\0")]
            # Name first, then the arguments in pieces, as OpenAI does.
            name, arguments = call["function"]["name"], call["function"]["arguments"]
            half = len(arguments) // 2
            return [
                {"tool_calls": [{"index": 0, **call, "function": {"name": name, "arguments": ""}}]},
                *({"tool_calls": [{"index": 0, "function": {"arguments": part}}]}
                  for part in (arguments[:half], arguments[half:])),
            ]

        async def events():
            for i in choices:
                for n, delta in enumerate(deltas()):
                    if n:
                        await asyncio.sleep(chunk_delay_ms / 1000)
                    role = {} if n else {"role": "assistant"}
                    yield event([{"index": i, "delta": {**role, **delta}, "finish_reason": None}])
                yield event([{"index": i, "delta": {}, "finish_reason": finish}])
            if (body.get("stream_options") or {}).get("include_usage"):
                yield event([], usage=usage)
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream", headers=headers)

    return app


def _rate(value: str) -> float:
    rate = float(value)
    if not 0 <= rate <= 1:
        raise argparse.ArgumentTypeError("must be from 0 to 1")
    return rate


def _delay(value: str) -> float:
    delay = float(value)
    if not 0 <= delay < math.inf:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return delay


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--latency-ms", type=_delay, default=0, help="wait before each answer")
    parser.add_argument("--chunk-delay-ms", type=_delay, default=20, help="wait between chunks")
    parser.add_argument("--error-rate", type=_rate, default=0, help="share of 500s, 0 to 1")
    parser.add_argument("--rate-limit-rate", type=_rate, default=0, help="share of 429s, 0 to 1")
    args = parser.parse_args()
    uvicorn.run(
        create_app(args.latency_ms, args.chunk_delay_ms, args.error_rate, args.rate_limit_rate),
        host=args.host, port=args.port, access_log=False,
    )
