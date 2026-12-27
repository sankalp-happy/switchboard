"""GET /v1/models and POST /v1/embeddings."""

import asyncio
import logging
import time
from typing import Any, List, Optional, Union

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from core import routes
from core.database import record_usage
from core.key_manager import key_manager
from core.metrics import PROVIDER_REQUESTS, TOKENS_PROCESSED
from core.schemas import ChatCompletionRequest, _OpenAIModel
from gateway import limits
from gateway.auth import Caller, require_client
from gateway.completions import RequestLog, _as_gateway_error
from gateway.completions import router as provider_router
from gateway.errors import GatewayError
from providers.base import TIMEOUT, LLMProvider, rate_limit_headers

logger = logging.getLogger("switchboard.models")
router = APIRouter()


def _url(provider: LLMProvider, path: str) -> str:
    """Adapters store the URL of their chat endpoint; the others are its siblings."""
    base = provider.base_url.removesuffix("/chat/completions").removesuffix("/messages")
    return f"{base}/{path}"


# ---- Models ---------------------------------------------------------------

LIST_TIMEOUT = 5.0
LIST_TTL = 600.0
LIST_RETRY = 60.0  # after a failure, so that a dead provider does not slow every call
MAX_PAGES = 20

# {url: (expires, models)}. By URL, not name: a custom provider's name can be reused.
_lists: dict[str, tuple[float, list[dict]]] = {}


async def _fetch(provider: LLMProvider, url: str) -> list[dict]:
    models: list[dict] = []
    params: dict = {}
    async with httpx.AsyncClient(timeout=LIST_TIMEOUT) as client:
        for _ in range(MAX_PAGES):
            response = await client.get(url, headers=provider.headers, params=params)
            response.raise_for_status()
            page = response.json()
            models += [
                # Google's ids carry a prefix that its chat endpoint does not need.
                {"id": item["id"].removeprefix("models/"), "created": item.get("created") or 0}
                for item in page["data"]
            ]
            if not page.get("has_more") or not page.get("last_id"):  # only Anthropic pages
                break
            params = {"after_id": page["last_id"]}
    return models


async def _provider_models(name: str) -> list[dict]:
    """What the provider says it serves. If it fails, what it said last time."""
    url, known = "", []
    try:
        api_key, _ = await key_manager.get_available_key(name)
        provider = (await provider_router.resolve_provider(name))(api_key=api_key)
        url = _url(provider, "models")
        expires, known = _lists.get(url, (0.0, []))
        if time.monotonic() < expires:
            return known
        known = await asyncio.wait_for(_fetch(provider, url), LIST_TIMEOUT)
        _lists[url] = (time.monotonic() + LIST_TTL, known)
    except Exception as e:
        logger.warning("Could not list the models of provider '%s': %r", name, e)
        if url:
            _lists[url] = (time.monotonic() + LIST_RETRY, known)
    return known


async def _list_models(caller: Caller) -> list[dict]:
    names = sorted({k["provider"] for k in await key_manager.list_keys() if k["is_enabled"]})
    lists = await asyncio.gather(*(_provider_models(name) for name in names))
    return [
        {"id": route["alias"], "object": "model", "created": 0, "owned_by": "switchboard"}
        for route in await routes.list_routes()
        if limits.model_allowed(caller, None, route["alias"])
    ] + [
        {"id": f"{name}/{model['id']}", "object": "model",
         "created": model["created"], "owned_by": name}
        for name, models in zip(names, lists)
        for model in models
        if limits.model_allowed(caller, name, model["id"])
    ]


@router.get("/v1/models")
async def list_models(caller: Caller = Depends(require_client)) -> dict:
    return {"object": "list", "data": await _list_models(caller)}


@router.get("/v1/models/{model_id:path}")
async def get_model(model_id: str, caller: Caller = Depends(require_client)) -> dict:
    for model in await _list_models(caller):
        if model["id"] == model_id:
            return model
    raise GatewayError(
        404, f"The model '{model_id}' does not exist or you do not have access to it.",
        "invalid_request_error", param="model", code="model_not_found",
    )


# ---- Embeddings -----------------------------------------------------------

class EmbeddingRequest(_OpenAIModel):
    model: str
    input: Union[str, List[Any]]
    provider: Optional[str] = None


async def _embed(name: str, body: dict, log: RequestLog) -> dict:
    """POST to the provider, trying its keys in the order and with the rules the router uses."""
    adapter = await provider_router.resolve_provider(name)
    best = await key_manager.get_available_key(name)
    keys = [best] + [key for key in await key_manager.get_all_keys(name) if key[1] != best[1]]
    log.trace.provider, log.trace.provider_model = name, body["model"]
    last_error: Exception | None = None

    def count(key_id: int, status: str) -> None:
        PROVIDER_REQUESTS.labels(provider=name, key_label=str(key_id), status=status).inc()

    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for api_key, key_id in keys:
            provider = adapter(api_key=api_key)
            log.trace.key_id = key_id
            log.trace.attempts += 1
            try:
                response = await client.post(
                    _url(provider, "embeddings"), headers=provider.headers, json=body)
                response.raise_for_status()
                data = response.json()
            except httpx.HTTPStatusError as e:
                last_error, status = e, e.response.status_code
                if status == 429:
                    count(key_id, "rate_limited")
                    await key_manager.mark_key_exhausted(key_id)
                elif status == 401:
                    count(key_id, "auth_error")
                    await key_manager.toggle_key(key_id, enabled=False)
                elif status >= 500:
                    count(key_id, "server_error")
                else:
                    count(key_id, "client_error")
                    raise  # every key would get the same answer
                continue
            except (httpx.HTTPError, ValueError) as e:
                last_error = e
                count(key_id, "error")
                continue

            tokens = (data.get("usage") or {}).get("prompt_tokens") or 0
            log.trace.usage = {"prompt_tokens": tokens}
            count(key_id, "success")
            TOKENS_PROCESSED.labels(
                provider=name, key_label=str(key_id), direction="input").inc(tokens)
            try:
                await key_manager.update_rate_limits(key_id, rate_limit_headers(response))
                await record_usage(key_id, tokens)
            except Exception as e:  # the caller's answer matters more than the statistics
                logger.warning("Failed to record usage for key %s: %s", key_id, e)
            return data

    raise GatewayError(
        502, f"All API keys failed for provider '{name}'. Tried {len(keys)} key(s). "
             f"Last error: {str(last_error) or repr(last_error)}", "upstream_error")


@router.post("/v1/embeddings")
async def embeddings(
    request: EmbeddingRequest, http_request: Request, caller: Caller = Depends(require_client)
) -> Response:
    # What the router, the limits and the log know how to read.
    target = ChatCompletionRequest(model=request.model, provider=request.provider, messages=[])
    log = RequestLog(target, caller, "/v1/embeddings", http_request.headers.get("x-request-id"))
    log.cache = "BYPASS"
    try:
        await provider_router.prepare(target)
        await limits.check(caller, target)
        if target.provider is None:
            # Vectors of different models cannot be compared, so failing over between a
            # route's targets would quietly corrupt whatever index they go into.
            raise GatewayError(400, "Embeddings need a concrete model, not a route alias.",
                               "invalid_request_error", param="model")
        if target.provider == "anthropic":
            raise GatewayError(400, "Provider 'anthropic' has no embeddings API.",
                               "invalid_request_error", param="model")
        body = request.model_dump(exclude_unset=True, exclude={"provider"})
        data = await _embed(target.provider, {**body, "model": target.model}, log)
        log.status = "success"
        return JSONResponse(
            data, headers={"X-Provider": target.provider, "X-Request-ID": log.request_id})
    except Exception as e:
        error = _as_gateway_error(e)
        log.fail(error, error.status, "error" if error.status >= 500 else "rejected")
        error.headers["X-Request-ID"] = log.request_id
        raise error from e
    finally:
        await log.write()
