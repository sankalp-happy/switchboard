"""
Admin API — CRUD for API keys and provider management.
Mounted at /admin in the gateway.
"""

import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AfterValidator, AnyHttpUrl, BaseModel, StringConstraints

from core import alerts
from core.config import settings
from core.key_manager import key_manager
from core.database import (
    add_provider,
    delete_provider,
    get_usage_stats,
    list_custom_providers,
)
from gateway.auth import require_admin
from routing.router import BUILT_IN_PROVIDERS

logger = logging.getLogger("switchboard.admin")

# The guard is declared on the router itself, not on the include_router() call
# in main.py, so it travels with the routes. Any remount, copy, or direct
# import of admin_router carries authentication with it — a guard attached at
# the mount site can be silently dropped by a future refactor, which is exactly
# the hole this module is being hardened against.
admin_router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)


# ---- request/response models ----

class AddKeyRequest(BaseModel):
    provider: str
    api_key: str
    label: str = ""


class ToggleKeyRequest(BaseModel):
    is_enabled: bool


def _plain_base_url(url: AnyHttpUrl) -> str:
    if url.username or url.password or url.query or url.fragment:
        raise ValueError("must not contain credentials, a query string or a fragment")
    # Accept the full endpoint too; the adapter adds this part itself.
    return str(url).rstrip("/").removesuffix("/chat/completions")


class AddProviderRequest(BaseModel):
    # Also used as a metric label and in the dashboard's HTML, hence the strict format.
    name: Annotated[
        str, StringConstraints(to_lower=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
    ]
    base_url: Annotated[AnyHttpUrl, AfterValidator(_plain_base_url)]


# ---- endpoints ----

@admin_router.post("/keys")
async def add_key(body: AddKeyRequest):
    """Add a new API key for a provider."""
    known = [*BUILT_IN_PROVIDERS, *await list_custom_providers()]
    if body.provider.lower() not in known:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown provider '{body.provider}'. Add it with POST /admin/providers "
            f"first, or use one of: {', '.join(sorted(known))}",
        )
    key_id = await key_manager.add_key(
        provider=body.provider,
        api_key=body.api_key,
        label=body.label,
    )
    return {"id": key_id, "message": "Key added successfully"}


@admin_router.get("/keys")
async def list_keys(provider: Optional[str] = None):
    """List all API keys (masked). Optionally filter by provider."""
    keys = await key_manager.list_keys(provider=provider)
    return {"keys": keys}


@admin_router.delete("/keys/{key_id}")
async def delete_key(key_id: int):
    """Delete an API key by ID."""
    deleted = await key_manager.delete_key(key_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Key not found")
    return {"message": "Key deleted"}


@admin_router.patch("/keys/{key_id}")
async def toggle_key(key_id: int, body: ToggleKeyRequest):
    """Enable or disable an API key."""
    updated = await key_manager.toggle_key(key_id, body.is_enabled)
    if not updated:
        raise HTTPException(status_code=404, detail="Key not found")
    return {"message": f"Key {'enabled' if body.is_enabled else 'disabled'}"}


@admin_router.get("/providers")
async def list_providers():
    """List every provider with key counts and health summary. Built-ins have no base_url."""
    all_keys = await key_manager.list_keys()
    custom = await list_custom_providers()
    providers = {
        name: {
            "provider": name,
            "base_url": custom.get(name),
            "total_keys": 0,
            "enabled_keys": 0,
            "keys_with_quota": 0,
        }
        for name in [*BUILT_IN_PROVIDERS, *custom]
    }
    for k in all_keys:
        prov = k["provider"]
        if prov not in providers:
            continue  # stored before unknown providers were rejected; nothing can use it
        providers[prov]["total_keys"] += 1
        if k["is_enabled"]:
            providers[prov]["enabled_keys"] += 1
        remaining = k.get("rate_limit_remaining_tokens")
        if remaining is None or remaining > 100:
            providers[prov]["keys_with_quota"] += 1
    return {"providers": list(providers.values())}


@admin_router.post("/providers")
async def create_provider(body: AddProviderRequest):
    """Add an OpenAI-compatible provider. Its URL cannot be changed afterwards."""
    if body.name in BUILT_IN_PROVIDERS or not await add_provider(body.name, body.base_url):
        raise HTTPException(
            status_code=409,
            detail=f"'{body.name}' is already a provider, or still has stored keys. "
            "Delete those first, or pick another name.",
        )
    logger.info(f"Added provider {body.name} at {body.base_url}")
    return {"provider": body.name, "base_url": body.base_url}


@admin_router.delete("/providers/{name}")
async def remove_provider(name: str):
    """Delete a custom provider and all of its keys."""
    if not await delete_provider(name.lower()):
        raise HTTPException(status_code=404, detail="No custom provider with that name")
    logger.info(f"Deleted provider {name.lower()} and its keys")
    return {"message": "Provider and its keys deleted"}


@admin_router.get("/keys/usage")
async def keys_usage():
    """Per-key request counts and token totals for last 24h and last 1 minute."""
    stats_24h = await get_usage_stats(minutes=1440)
    stats_1m = await get_usage_stats(minutes=1)

    # Index 1-minute stats by key_id for easy merge
    one_min_map = {s["key_id"]: s for s in stats_1m}

    result = []
    for s in stats_24h:
        kid = s["key_id"]
        one_min = one_min_map.get(kid, {})
        result.append({
            "id": kid,
            "label": s["label"],
            "provider": s["provider"],
            "last_24h": {
                "request_count": s["request_count"],
                "total_tokens": s["total_tokens"],
            },
            "last_1m": {
                "request_count": one_min.get("request_count", 0),
                "total_tokens": one_min.get("total_tokens", 0),
            },
        })
    return {"keys": result}


@admin_router.get("/stats")
async def get_stats():
    """Basic stats: total keys, active keys, rate-limit status per key."""
    all_keys = await key_manager.list_keys()
    total = len(all_keys)
    active = sum(1 for k in all_keys if k["is_enabled"])
    return {
        "total_keys": total,
        "active_keys": active,
        "keys": [
            {
                "id": k["id"],
                "provider": k["provider"],
                "label": k["label"],
                "is_enabled": bool(k["is_enabled"]),
                "api_key_masked": k["api_key_masked"],
                "rate_limit_remaining_tokens": k.get("rate_limit_remaining_tokens"),
                "rate_limit_remaining_requests": k.get("rate_limit_remaining_requests"),
                "rate_limit_reset_tokens": k.get("rate_limit_reset_tokens"),
                "rate_limit_reset_requests": k.get("rate_limit_reset_requests"),
                "last_used_at": k.get("last_used_at"),
            }
            for k in all_keys
        ],
    }


@admin_router.post("/alerts/test")
async def test_alert():
    """Send a test message to ALERT_WEBHOOK_URL."""
    if not settings.ALERT_WEBHOOK_URL:
        raise HTTPException(status_code=400, detail="ALERT_WEBHOOK_URL is not set.")
    if problem := await alerts.post("Test message from SwitchBoard. Alerts will arrive here."):
        raise HTTPException(status_code=502, detail=f"Not delivered: {problem}.")
    return {"message": "The webhook accepted the test message"}
