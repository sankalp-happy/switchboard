"""
SQLite database layer for Switchboard configuration storage.
Stores API keys (encrypted) and provider configs.

Uses a singleton connection with WAL mode and busy_timeout
so concurrent async tasks don't get 'database is locked'.
"""

import asyncio
import aiosqlite
import os
import logging
from datetime import datetime, timedelta, timezone
from core.config import settings

logger = logging.getLogger("switchboard.database")

DB_PATH = settings.SQLITE_DB_PATH

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    api_key_encrypted TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    is_enabled INTEGER NOT NULL DEFAULT 1,
    rate_limit_remaining_tokens INTEGER,
    rate_limit_remaining_requests INTEGER,
    rate_limit_reset_tokens TEXT,
    rate_limit_reset_requests TEXT,
    rate_limit_resets_at TEXT,
    last_used_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS provider_config (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL UNIQUE,
    is_enabled INTEGER NOT NULL DEFAULT 1,
    base_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS key_usage_buckets (
    key_id INTEGER NOT NULL,
    bucket_minute TEXT NOT NULL,
    request_count INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key_id, bucket_minute),
    FOREIGN KEY (key_id) REFERENCES api_keys(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_usage_bucket_minute
    ON key_usage_buckets(bucket_minute);

-- Tokens handed to API callers. Only a hash is stored; the token is shown once.
CREATE TABLE IF NOT EXISTS client_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    token_prefix TEXT NOT NULL,
    is_enabled INTEGER NOT NULL DEFAULT 1,
    rpm_limit INTEGER,                      -- NULL = unlimited, here and below
    tpm_limit INTEGER,
    budget_usd REAL,
    budget_period TEXT NOT NULL DEFAULT 'month',  -- 'day' or 'month', UTC
    allowed_models TEXT NOT NULL DEFAULT '[]',    -- JSON list; empty = all
    expires_at TEXT,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);

-- An alias clients use as `model`, and the providers/models that can serve it.
CREATE TABLE IF NOT EXISTS model_routes (
    alias TEXT PRIMARY KEY,
    strategy TEXT NOT NULL DEFAULT 'priority',    -- 'priority' or 'weighted'
    targets TEXT NOT NULL,                        -- JSON [{provider, model, weight}]
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_prices (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    input_per_mtok REAL NOT NULL,                 -- USD per million tokens
    output_per_mtok REAL NOT NULL,
    cached_input_per_mtok REAL,                   -- NULL = same as input, here and below
    cache_write_per_mtok REAL,
    PRIMARY KEY (provider, model)
);

-- One row per request that was well-formed and had a valid token. Never holds prompt or response text.
CREATE TABLE IF NOT EXISTS request_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,                     -- UTC, 2026-01-31T12:00:00.000Z
    request_id TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    caller_id TEXT NOT NULL,
    caller_name TEXT NOT NULL,
    client_key_id INTEGER,
    model TEXT NOT NULL,                          -- as the caller asked for it
    provider TEXT,                                -- who answered, and with what
    provider_model TEXT,
    key_id INTEGER,
    status TEXT NOT NULL,                         -- success | error | cancelled | rejected
    http_status INTEGER NOT NULL,
    stream INTEGER NOT NULL,
    cache TEXT NOT NULL,                          -- HIT | MISS | BYPASS
    prompt_tokens INTEGER NOT NULL DEFAULT 0,     -- including the next two
    cached_tokens INTEGER NOT NULL DEFAULT 0,     -- read from the provider's prompt cache
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    usage_estimated INTEGER NOT NULL DEFAULT 0,   -- 1 = the provider never reported it
    cost_usd REAL,                                -- NULL = no price known
    saved_usd REAL,                               -- what a cache hit would have cost
    latency_ms REAL NOT NULL,
    ttft_ms REAL,                                 -- streams: time to first chunk
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_request_log_created ON request_log(created_at);
CREATE INDEX IF NOT EXISTS idx_request_log_client ON request_log(client_key_id, created_at, cost_usd);
"""

# Columns that databases created by an earlier version do not have yet.
ADDED_COLUMNS = [
    ("api_keys", "rate_limit_resets_at", "TEXT"),
    ("model_prices", "cached_input_per_mtok", "REAL"),
    ("model_prices", "cache_write_per_mtok", "REAL"),
    ("request_log", "cached_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("request_log", "cache_write_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("request_log", "usage_estimated", "INTEGER NOT NULL DEFAULT 0"),
]

# ---------------------------------------------------------------------------
# Singleton connection — avoids "database is locked" under concurrency
# ---------------------------------------------------------------------------
_db_conn: aiosqlite.Connection | None = None
_db_lock = asyncio.Lock()


async def get_db() -> aiosqlite.Connection:
    """Return the shared database connection (created on first call)."""
    global _db_conn
    if _db_conn is not None:
        return _db_conn

    async with _db_lock:
        # Double-check after acquiring lock
        if _db_conn is not None:
            return _db_conn

        os.makedirs(os.path.dirname(DB_PATH) if os.path.dirname(DB_PATH) else ".", exist_ok=True)
        db = await aiosqlite.connect(DB_PATH)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        # Safe with WAL: a power cut can lose the last moments, never corrupt the file. The
        # default syncs to disk on every commit, several times per request.
        await db.execute("PRAGMA synchronous=NORMAL")
        await db.execute("PRAGMA busy_timeout=5000")  # wait up to 5s instead of failing
        await db.execute("PRAGMA foreign_keys=ON")
        _db_conn = db
        return _db_conn


async def close_db() -> None:
    """Without this the connection's thread keeps the process alive after shutdown."""
    global _db_conn
    db, _db_conn = _db_conn, None
    if db is not None:
        await db.close()


async def init_db():
    """Initialize the database schema. Called once at startup."""
    logger.info(f"Initializing SQLite database at {DB_PATH}")
    db = await get_db()
    await db.executescript(SCHEMA_SQL)
    await db.commit()

    # --- lightweight migrations ---
    for table, column, definition in ADDED_COLUMNS:
        cursor = await db.execute(f"PRAGMA table_info({table})")
        if column not in {row[1] for row in await cursor.fetchall()}:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            await db.commit()
            logger.info("Migrated: added column %s.%s", table, column)

    logger.info("Database schema initialized successfully.")


# ---------------------------------------------------------------------------
# Custom providers
# ---------------------------------------------------------------------------

async def add_provider(name: str, base_url: str) -> bool:
    """Returns False if the name is taken, or keys are already stored under it."""
    db = await get_db()
    # The key check is a security rule: stored keys must never start going to a URL that
    # was not there when they were added.
    cursor = await db.execute(
        """
        INSERT OR IGNORE INTO provider_config (provider, base_url)
        SELECT ?, ? WHERE NOT EXISTS (SELECT 1 FROM api_keys WHERE provider = ?)
        """,
        (name, base_url, name),
    )
    await db.commit()
    return cursor.rowcount > 0


async def list_custom_providers() -> dict[str, str]:
    """{name: base_url} of every provider added through the admin API."""
    db = await get_db()
    cursor = await db.execute("SELECT provider, base_url FROM provider_config ORDER BY provider")
    return {row["provider"]: row["base_url"] for row in await cursor.fetchall()}


async def delete_provider(name: str) -> bool:
    """Delete a custom provider together with its keys. Returns False if there is none."""
    db = await get_db()
    cursor = await db.execute("DELETE FROM provider_config WHERE provider = ?", (name,))
    if cursor.rowcount > 0:
        await db.execute("DELETE FROM api_keys WHERE provider = ?", (name,))
    await db.commit()
    return cursor.rowcount > 0


# ---------------------------------------------------------------------------
# Per-key usage tracking (minute-level buckets)
# ---------------------------------------------------------------------------

async def record_usage(key_id: int, tokens: int = 0) -> None:
    """Increment request count and token total for the current minute bucket."""
    db = await get_db()
    bucket = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    await db.execute(
        """
        INSERT INTO key_usage_buckets (key_id, bucket_minute, request_count, total_tokens)
        VALUES (?, ?, 1, ?)
        ON CONFLICT(key_id, bucket_minute) DO UPDATE SET
            request_count = request_count + 1,
            total_tokens  = total_tokens + excluded.total_tokens
        """,
        (key_id, bucket, tokens),
    )
    await db.commit()


async def get_usage_stats(minutes: int) -> list[dict]:
    """
    Return per-key aggregated usage for the last `minutes` minutes.
    Returns list of dicts: {key_id, label, provider, request_count, total_tokens}
    """
    db = await get_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M")
    cursor = await db.execute(
        """
        SELECT k.id AS key_id, k.label, k.provider,
               COALESCE(SUM(u.request_count), 0) AS request_count,
               COALESCE(SUM(u.total_tokens), 0)  AS total_tokens
        FROM api_keys k
        LEFT JOIN key_usage_buckets u
            ON k.id = u.key_id AND u.bucket_minute >= ?
        GROUP BY k.id
        ORDER BY k.id
        """,
        (cutoff,),
    )
    rows = await cursor.fetchall()
    return [
        {
            "key_id": row["key_id"],
            "label": row["label"],
            "provider": row["provider"],
            "request_count": row["request_count"],
            "total_tokens": row["total_tokens"],
        }
        for row in rows
    ]


async def cleanup_old_buckets() -> int:
    """Delete usage buckets older than 25 hours. Returns rows deleted."""
    db = await get_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M")
    cursor = await db.execute(
        "DELETE FROM key_usage_buckets WHERE bucket_minute < ?",
        (cutoff,),
    )
    await db.commit()
    return cursor.rowcount
