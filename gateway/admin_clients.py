"""Admin API for client tokens: create, limit, revoke."""

from fastapi import APIRouter, Depends

from gateway.auth import require_admin

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])
