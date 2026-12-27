"""Admin API for client tokens: create, limit, revoke."""

import logging
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from core import client_keys
from gateway.auth import require_admin

logger = logging.getLogger("switchboard.admin")

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


def _utc(moment: datetime) -> datetime:
    try:
        return moment.astimezone(timezone.utc)
    except OverflowError as e:
        raise ValueError("is out of range") from e


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Limit = Annotated[int, Field(gt=0, le=10**12)]  # the cap keeps it inside SQLite's integers
Pattern = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class CreateClientRequest(BaseModel):
    # A misspelt limit must be an error, not a token without that limit.
    model_config = ConfigDict(extra="forbid")

    name: Name
    rpm_limit: Limit | None = Field(None, description="Requests per minute. Null = unlimited.")
    tpm_limit: Limit | None = Field(
        None, description="Tokens per minute, counted when a request finishes. Null = unlimited."
    )
    budget_usd: float | None = Field(
        None, gt=0, allow_inf_nan=False,
        description="Spending limit per budget_period. Null = unlimited. Only requests with a "
        "known price count: set prices with PUT /admin/prices, or unpriced models are free.",
    )
    budget_period: Literal["day", "month"] = Field(
        "month", description="Budgets restart at UTC midnight, or on the first of the UTC month."
    )
    allowed_models: list[Pattern] | None = Field(
        None, max_length=200,
        description="Route aliases, model names or provider/model, with * ? [] wildcards. "
        "An entry with a slash always starts with the provider. Case-sensitive. "
        "Empty or null = all.",
    )
    expires_at: Annotated[AwareDatetime, AfterValidator(_utc)] | None = Field(
        None, description="With a UTC offset. Null = never."
    )


class UpdateClientRequest(CreateClientRequest):
    """Absent fields stay as they are. Null clears a limit, and is refused for these three."""
    name: Name = None
    budget_period: Literal["day", "month"] = None
    is_enabled: bool = None


@router.post("/clients", status_code=201)
async def create_client(body: CreateClientRequest):
    """Create a client token. This response is the only place the token is ever shown."""
    client = await client_keys.create(body.model_dump())
    logger.info("Created client %s", client["id"])
    return client


@router.get("/clients")
async def list_clients():
    return {"clients": await client_keys.list_all()}


@router.patch("/clients/{client_id}")
async def update_client(client_id: int, body: UpdateClientRequest):
    """Change a client. Applies from its next request on."""
    client = await client_keys.update(client_id, body.model_dump(exclude_unset=True))
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")
    logger.info("Updated client %s: %s", client_id, ", ".join(sorted(body.model_fields_set)))
    return client


@router.delete("/clients/{client_id}")
async def delete_client(client_id: int):
    """Revoke a token for good. Its past requests stay in the request log."""
    if not await client_keys.delete(client_id):
        raise HTTPException(status_code=404, detail="Client not found")
    logger.info("Deleted client %s", client_id)
    return {"message": "Client deleted"}
