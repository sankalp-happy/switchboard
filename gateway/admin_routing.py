"""Admin API for model aliases and provider health."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from core import routes
from core.database import list_custom_providers
from gateway.auth import require_admin
from routing.breaker import breakers
from routing.router import BUILT_IN_PROVIDERS

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

# No slash: that is how `provider/model` is told apart from an alias.
Alias = Annotated[str, Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]


class RouteTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Annotated[str, StringConstraints(to_lower=True)]
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    weight: int = Field(default=1, ge=1, le=1000)


class RouteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy: Literal["priority", "weighted"] = "priority"
    targets: list[RouteTarget] = Field(min_length=1, max_length=10)


@router.get("/routes")
async def list_routes():
    """List every model alias and its targets."""
    return {"routes": await routes.list_routes()}


@router.put("/routes/{alias}")
async def put_route(alias: Alias, body: RouteRequest):
    """Create or replace a model alias."""
    known = [*BUILT_IN_PROVIDERS, *await list_custom_providers()]
    for target in body.targets:
        if target.provider not in known:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown provider '{target.provider}'. "
                f"Use one of: {', '.join(sorted(known))}",
            )
    await routes.save_route(alias, body.strategy, [t.model_dump() for t in body.targets])
    return {"alias": alias, **body.model_dump()}


@router.delete("/routes/{alias}")
async def delete_route(alias: str):
    """Delete a model alias."""
    if not await routes.delete_route(alias):
        raise HTTPException(status_code=404, detail="Route not found")
    return {"message": "Route deleted"}


@router.get("/health")
async def provider_health():
    """Each provider's circuit breaker, as seen by this gateway process."""
    return {"providers": [
        {
            "provider": name,
            "state": breakers[name].state,
            "consecutive_failures": breakers[name].failures,
            "retry_in_seconds": round(breakers[name].retry_in, 1),
        }
        for name in [*BUILT_IN_PROVIDERS, *await list_custom_providers()]
    ]}
