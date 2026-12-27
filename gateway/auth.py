"""
Bearer-token authentication for the gateway.

Lives in its own module by necessity: ``gateway/main.py`` imports
``admin_router`` from ``gateway/admin.py``, so ``admin.py`` importing a guard
from ``main.py`` would be a circular import.

Two scopes, with admin as a superset of client:

    Authorization: Bearer <token>
              │
              ▼
      _extract_bearer()  ──► absent / not "Bearer x" / empty ──► 401
              │
              ▼
      ┌───────────────────────────────────────────────┐
      │  require_admin   token ∈ ADMIN         ──► pass│
      │                  otherwise             ──► 403 │
      ├───────────────────────────────────────────────┤
      │  require_client  token ∈ CLIENT ∪ ADMIN ─► pass│
      │                  usable in client_keys ──► pass│
      │                  otherwise             ──► 403 │
      └───────────────────────────────────────────────┘

The superset rule exists so the admin dashboard can hold a single credential
and still use the test-chat panel, which calls /v1/chat/completions.

Both environment token sets are parsed ONCE at import into frozensets — never per request.
Validation also runs at import rather than in the FastAPI lifespan, because
httpx's ASGITransport does not run lifespan, which would leave the fail-closed
behaviour untested. Import time is still startup.

Tokens created through /admin/clients live in the client_keys table instead and are
looked up per request, so revoking one works at once. They only ever have client scope.

Rotation: both settings accept a comma-separated list, so a token can be added,
callers migrated, and the old one removed without a coordinated cutover. The
new set takes effect on the next restart.
"""

import hashlib
import logging
import secrets
from dataclasses import dataclass
from typing import Optional

from fastapi import Header, HTTPException

from core import client_keys
from core.config import settings

logger = logging.getLogger("switchboard.auth")


@dataclass(frozen=True)
class Caller:
    """Who is calling. `id` is stable and safe to log; it never contains the token."""
    id: str
    name: str
    client_key_id: Optional[int] = None  # set for tokens created through /admin/clients
    rpm_limit: Optional[int] = None      # None = unlimited, here and below
    tpm_limit: Optional[int] = None
    budget_usd: Optional[float] = None
    budget_period: str = "month"         # 'day' or 'month', UTC
    allowed_models: tuple[str, ...] = () # empty = all


def _parse_tokens(raw: str) -> frozenset:
    """
    Parse a comma-separated token list into a frozenset.

    Strips surrounding whitespace, drops empty entries, and collapses
    duplicates. ``"" -> frozenset()``, which is what makes the config
    validation below able to detect an unset variable.
    """
    if not raw:
        return frozenset()
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


ADMIN_TOKENS = _parse_tokens(settings.ADMIN_TOKENS)
CLIENT_TOKENS = _parse_tokens(settings.CLIENT_TOKENS)


def validate_auth_config(
    admin_tokens: Optional[frozenset] = None,
    client_tokens: Optional[frozenset] = None,
) -> None:
    """
    Fail closed: refuse to start unless both token sets are populated.

    Mirrors the ENCRYPTION_KEY contract in core/key_manager.py — one rule for
    every required secret. An unset token must never mean "auth disabled".

    The optional arguments exist so this can be tested directly without
    reloading the module.
    """
    admin = ADMIN_TOKENS if admin_tokens is None else admin_tokens
    client = CLIENT_TOKENS if client_tokens is None else client_tokens

    missing = []
    if not admin:
        missing.append("ADMIN_TOKENS")
    if not client:
        missing.append("CLIENT_TOKENS")

    if missing:
        raise RuntimeError(
            f"{' and '.join(missing)} not set. The gateway refuses to start "
            "without authentication configured. Run ./setup.sh to generate "
            "tokens, or generate one yourself with: "
            "python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )


validate_auth_config()


def _extract_bearer(authorization: Optional[str]) -> Optional[str]:
    """Pull the token out of an ``Authorization: Bearer <token>`` header."""
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def _token_matches(provided: str, allowed: frozenset) -> bool:
    """
    Constant-time membership check.

    ``provided in allowed`` would be a plain hash lookup and is not
    constant-time, and ``compare_digest`` cannot take a set. The loop
    deliberately does NOT early-exit on a match so that timing does not
    reveal the position of the matching token.
    """
    matched = False
    for token in allowed:
        # As bytes: given a str with non-ASCII characters, compare_digest raises.
        if secrets.compare_digest(provided.encode(), token.encode()):
            matched = True
    return matched


def _require_bearer(authorization: Optional[str]) -> str:
    token = _extract_bearer(authorization)
    if token is None:
        raise HTTPException(
            status_code=401,
            detail="Missing or malformed Authorization header. "
                   "Expected: Authorization: Bearer <token>",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token


def _reject(scope: str) -> HTTPException:
    logger.warning("Rejected a request with an invalid %s token.", scope)
    return HTTPException(status_code=403, detail="Invalid credentials")


async def require_admin(authorization: Optional[str] = Header(None)) -> None:
    """Guard for /admin/* and the OpenAPI docs routes. Only ever looks at ADMIN_TOKENS."""
    if not _token_matches(_require_bearer(authorization), ADMIN_TOKENS):
        raise _reject("admin")


async def require_client(
    authorization: Optional[str] = Header(None), x_api_key: Optional[str] = Header(None)
) -> Caller:
    """Guard for /v1/*. Admin tokens are accepted here too (superset)."""
    if authorization is None and x_api_key:  # what the Anthropic SDKs send
        authorization = f"Bearer {x_api_key}"
    token = _require_bearer(authorization)
    # Checked first, so these keep working if the database does not.
    if _token_matches(token, CLIENT_TOKENS | ADMIN_TOKENS):
        digest = hashlib.sha256(token.encode()).hexdigest()[:12]
        kind = "admin" if _token_matches(token, ADMIN_TOKENS) else "env"
        return Caller(id=f"{kind}:{digest}", name=f"{kind}-{digest[:4]}")

    try:
        key = await client_keys.find_usable(token)
    except Exception as e:
        logger.error("Could not look up a client token: %r", e)
        raise HTTPException(status_code=503, detail="Could not verify credentials") from e
    if key is None:
        raise _reject("client")
    return Caller(
        id=f"key:{key['id']}",
        name=key["name"],
        client_key_id=key["id"],
        rpm_limit=key["rpm_limit"],
        tpm_limit=key["tpm_limit"],
        budget_usd=key["budget_usd"],
        budget_period=key["budget_period"],
        allowed_models=tuple(key["allowed_models"]),
    )
