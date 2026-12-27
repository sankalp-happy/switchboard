"""GET /v1/models and POST /v1/embeddings."""

import asyncio
import logging
import time
from functools import partial
from typing import Any, AsyncIterator, List, Optional, Union

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import Field

from core import http, routes
from core.key_manager import key_manager
from core.schemas import ChatCompletionRequest, _OpenAIModel
from gateway import limits
from gateway.auth import Caller, require_client
from gateway.completions import RequestLog, _as_gateway_error
from gateway.completions import router as provider_router
from gateway.errors import GatewayError
from providers.base import LLMProvider, rate_limit_headers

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
    for _ in range(MAX_PAGES):
        response = await http.client().get(url, headers=provider.headers, params=params)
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
        api_key, _ = next(await key_manager.get_keys(name))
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
    model: str = Field(max_length=200)
    input: Union[str, List[Any]]
    provider: Optional[str] = Field(default=None, max_length=200)


async def _embed(
    original: EmbeddingRequest, provider, provider_name, key_id, target, trace
) -> AsyncIterator[dict]:
    """One upstream call, in the form the router's failover loop runs."""
    start = time.monotonic()
    body = original.model_dump(exclude_unset=True, exclude={"provider"}) | {"model": target.model}
    response = await http.client().post(
        _url(provider, "embeddings"), headers=provider.headers, json=body)
    if response.status_code == 401:
        # Not raised as it is, because the router would disable the key. It may be fine for
        # chat and only lack permission for this, and any caller can ask for embeddings.
        raise GatewayError(
            502, "The provider refused the key for embeddings.", "upstream_error")
    response.raise_for_status()
    data = response.json()
    trace.usage = {"prompt_tokens": (data.get("usage") or {}).get("prompt_tokens") or 0}
    await provider_router.save_quota(key_id, rate_limit_headers(response))
    await provider_router.record(
        provider_name, key_id, "success", time.monotonic() - start, trace.usage)
    yield data


@router.post("/v1/embeddings")
async def embeddings(
    request: EmbeddingRequest, http_request: Request, caller: Caller = Depends(require_client)
) -> Response:
    # What the router, the limits and the log know how to read.
    extra = request.model_extra or {}
    target = ChatCompletionRequest(
        model=request.model, provider=request.provider, messages=[],
        **{name: extra[name] for name in limits.STEERING_FIELDS if name in extra},
    )
    log = RequestLog(target, caller, "/v1/embeddings", http_request.headers.get("x-request-id"))
    log.cache = "BYPASS"
    try:
        route = await provider_router.prepare(target)
        log.held = await limits.check(caller, target, route)
        if target.provider is None:
            # Vectors of different models cannot be compared, so failing over between a
            # route's targets would quietly corrupt whatever index they go into.
            raise GatewayError(400, "Embeddings need a concrete model, not a route alias.",
                               "invalid_request_error", param="model")
        if target.provider == "anthropic":
            raise GatewayError(400, "Provider 'anthropic' has no embeddings API.",
                               "invalid_request_error", param="model")
        data = await provider_router.route_request(target, log.trace, partial(_embed, request))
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
