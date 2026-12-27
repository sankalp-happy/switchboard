"""Admin API for the response cache."""

from fastapi import APIRouter, Depends, HTTPException

from cache.redis_client import CacheUnavailable
from gateway.auth import require_admin
from gateway.completions import cache

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


@router.get("/cache")
async def cache_status():
    try:
        status, entries = "ok", await cache.count()
    except CacheUnavailable:
        status, entries = "unavailable", 0
    return {
        "status": status,
        "entries": entries,
        "ttl_seconds": cache.ttl,
        "similarity_threshold": cache.similarity_threshold,
        "semantic_enabled": cache.genai_client is not None,
    }


@router.delete("/cache")
async def clear_cache():
    try:
        return {"deleted": await cache.clear()}
    except CacheUnavailable as e:
        raise HTTPException(503, str(e)) from e
