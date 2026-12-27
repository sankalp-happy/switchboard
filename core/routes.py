"""Model aliases: a name clients send as `model`, and the targets that can answer it."""

import json
from datetime import datetime, timezone

from core.database import get_db


def _route(row) -> dict:
    return {
        "alias": row["alias"],
        "strategy": row["strategy"],
        "targets": json.loads(row["targets"]),
    }


async def list_routes() -> list[dict]:
    """Every alias as {alias, strategy, targets: [{provider, model, weight}]}."""
    db = await get_db()
    cursor = await db.execute("SELECT * FROM model_routes ORDER BY alias")
    return [_route(row) for row in await cursor.fetchall()]


async def get_route(alias: str) -> dict | None:
    db = await get_db()
    cursor = await db.execute("SELECT * FROM model_routes WHERE alias = ?", (alias,))
    row = await cursor.fetchone()
    return _route(row) if row else None


async def save_route(alias: str, strategy: str, targets: list[dict]) -> None:
    """Create the alias, or replace what it points to."""
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    db = await get_db()
    await db.execute(
        """
        INSERT INTO model_routes (alias, strategy, targets, created_at) VALUES (?, ?, ?, ?)
        ON CONFLICT(alias) DO UPDATE SET strategy = excluded.strategy, targets = excluded.targets
        """,
        (alias, strategy, json.dumps(targets), now),
    )
    await db.commit()


async def delete_route(alias: str) -> bool:
    db = await get_db()
    cursor = await db.execute("DELETE FROM model_routes WHERE alias = ?", (alias,))
    await db.commit()
    return cursor.rowcount > 0
