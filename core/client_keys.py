"""Client tokens created through the admin API. Only a hash of each token is stored."""

import hashlib
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone

from core import request_log
from core.database import get_db

logger = logging.getLogger("switchboard.client_keys")

LAST_USED_RESOLUTION = timedelta(minutes=1)


def timestamp(moment: datetime) -> str:
    """The one format used in these tables, so that timestamps compare as strings."""
    utc = moment.astimezone(timezone.utc)
    return utc.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _hash(token: str) -> str:
    # Unsalted and fast is fine here: the token is 256 random bits, not a password.
    return hashlib.sha256(token.encode()).hexdigest()


async def period_spend(key_id: int, period: str) -> float:
    """USD spent since UTC midnight ('day') or the first of the UTC month ('month')."""
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "month":
        start = start.replace(day=1)
    return await request_log.spend_usd(key_id, timestamp(start))


async def _public(row) -> dict:
    """What the admin API shows: everything but the hash."""
    client = {name: row[name] for name in row.keys() if name != "token_hash"}
    client["is_enabled"] = bool(client["is_enabled"])
    client["allowed_models"] = json.loads(client["allowed_models"])
    client["spent_usd"] = await period_spend(client["id"], client["budget_period"])
    return client


def _columns(fields: dict) -> dict:
    if fields.get("expires_at"):
        fields = {**fields, "expires_at": timestamp(fields["expires_at"])}
    if "allowed_models" in fields:
        fields = {**fields, "allowed_models": json.dumps(fields["allowed_models"] or [])}
    return fields


# Column names below come from the admin API's request models, never from the caller.

async def create(fields: dict) -> dict:
    """Returns the client plus its `token`, which cannot be read again."""
    token = "sb-" + secrets.token_urlsafe(32)
    columns = _columns(fields) | {
        "token_hash": _hash(token),
        "token_prefix": token[:8],
        "created_at": timestamp(datetime.now(timezone.utc)),
    }
    db = await get_db()
    cursor = await db.execute(
        f"INSERT INTO client_keys ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' * len(columns))})",
        tuple(columns.values()),
    )
    await db.commit()
    return {**await get(cursor.lastrowid), "token": token}


async def get(key_id: int) -> dict | None:
    db = await get_db()
    cursor = await db.execute("SELECT * FROM client_keys WHERE id = ?", (key_id,))
    row = await cursor.fetchone()
    return await _public(row) if row else None


async def list_all() -> list[dict]:
    db = await get_db()
    cursor = await db.execute("SELECT * FROM client_keys ORDER BY id")
    return [await _public(row) for row in await cursor.fetchall()]


async def update(key_id: int, fields: dict) -> dict | None:
    """Changes only the given fields. Returns None if there is no such client."""
    if fields:
        columns = _columns(fields)
        db = await get_db()
        await db.execute(
            f"UPDATE client_keys SET {', '.join(f'{name} = ?' for name in columns)} WHERE id = ?",
            (*columns.values(), key_id),
        )
        await db.commit()
    return await get(key_id)


async def delete(key_id: int) -> bool:
    db = await get_db()
    cursor = await db.execute("DELETE FROM client_keys WHERE id = ?", (key_id,))
    await db.commit()
    return cursor.rowcount > 0


async def find_usable(token: str) -> dict | None:
    """
    The row for this token if it is enabled and has not expired. Read from the database on
    every request, so that revoking a token works immediately.
    """
    now = datetime.now(timezone.utc)
    db = await get_db()
    cursor = await db.execute(
        "SELECT * FROM client_keys WHERE token_hash = ? AND is_enabled = 1 "
        "AND (expires_at IS NULL OR expires_at > ?)",
        (_hash(token), timestamp(now)),
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    if (row["last_used_at"] or "") <= timestamp(now - LAST_USED_RESOLUTION):
        try:
            await db.execute(
                "UPDATE client_keys SET last_used_at = ? WHERE id = ?", (timestamp(now), row["id"])
            )
            await db.commit()
        except Exception as e:  # only bookkeeping; the token itself was checked above
            logger.warning("Could not update last_used_at of client %s: %s", row["id"], e)
    return {**dict(row), "allowed_models": json.loads(row["allowed_models"])}
