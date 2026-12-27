"""
API Key Manager — handles multi-key storage, Fernet encryption,
rate-limit tracking, and key selection for provider routing.
"""

import logging
import re
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from typing import Optional, Tuple, List, Dict, Any, Iterator

from cryptography.fernet import Fernet

from core.config import settings
from core.database import get_db

logger = logging.getLogger("switchboard.key_manager")


def _get_fernet() -> Fernet:
    """Return a Fernet instance using ENCRYPTION_KEY from settings."""
    key = settings.ENCRYPTION_KEY
    if not key:
        raise RuntimeError(
            "ENCRYPTION_KEY is not set. Generate one with: "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
    return Fernet(key.encode() if isinstance(key, str) else key)


def encrypt_key(plain: str) -> str:
    return _get_fernet().encrypt(plain.encode()).decode()


def decrypt_key(token: str) -> str:
    return _get_fernet().decrypt(token.encode()).decode()


def mask_key(plain: str) -> str:
    """Show first 4 and last 4 chars only."""
    if len(plain) <= 10:
        return "****"
    return f"{plain[:4]}...{plain[-4:]}"


# ---------------------------------------------------------------------------
# Rate-limit header parsing (Groq / OpenAI compatible)
# ---------------------------------------------------------------------------

def parse_rate_limit_headers(headers: dict) -> Dict[str, Any]:
    """
    Extract rate limit info from provider response headers.
    Groq headers:
        x-ratelimit-limit-requests, x-ratelimit-remaining-requests,
        x-ratelimit-reset-requests,
        x-ratelimit-limit-tokens, x-ratelimit-remaining-tokens,
        x-ratelimit-reset-tokens
    """
    mapping = {
        "rate_limit_remaining_tokens": "x-ratelimit-remaining-tokens",
        "rate_limit_remaining_requests": "x-ratelimit-remaining-requests",
        "rate_limit_reset_tokens": "x-ratelimit-reset-tokens",
        "rate_limit_reset_requests": "x-ratelimit-reset-requests",
    }
    result: Dict[str, Any] = {}
    for field, header in mapping.items():
        val = headers.get(header)
        if val is not None:
            if "remaining" in field:
                try:
                    result[field] = int(val)
                except ValueError:
                    pass
            else:
                result[field] = str(val)
    return result


_UNIT_SECONDS = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}
_DURATION_PART = r"(\d+(?:\.\d+)?)(ms|h|m|s)"


def parse_duration_to_seconds(duration_str: str) -> float:
    """
    Seconds in a duration such as '1h2m3s', '6.123s', '500ms', or '30' (already seconds).
    Anything else counts as 60: too long a pause is cheaper than hammering a spent key.
    """
    text = duration_str.strip()
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return float(text)
    if re.fullmatch(f"(?:{_DURATION_PART})+", text):
        return sum(float(n) * _UNIT_SECONDS[unit] for n, unit in re.findall(_DURATION_PART, text))
    return 60.0


def parse_retry_after(value: str | None) -> float | None:
    """Seconds to wait according to a Retry-After header: a number or an HTTP date."""
    if not value:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", value.strip()):
        return float(value)
    try:
        when = parsedate_to_datetime(value)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _seconds_from_now(seconds: float) -> str:
    # Capped, because the number comes from a provider and a huge one overflows the date.
    seconds = min(seconds, 30 * 86400)
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


# ---------------------------------------------------------------------------
# CRUD + selection
# ---------------------------------------------------------------------------

class KeyManager:
    """Singleton-style manager — instantiate once at startup."""

    MIN_TOKENS_THRESHOLD = 100  # consider a key "exhausted" below this
    # In SQL. An unknown quota is not a used-up one.
    _USED_UP = (
        f"(COALESCE(rate_limit_remaining_tokens <= {MIN_TOKENS_THRESHOLD}, 0) "
        "OR COALESCE(rate_limit_remaining_requests <= 0, 0))"
    )

    # ---- key CRUD ----

    async def add_key(
        self,
        provider: str,
        api_key: str,
        label: str = "",
    ) -> int:
        encrypted = encrypt_key(api_key)
        db = await get_db()
        cursor = await db.execute(
            "INSERT INTO api_keys (provider, api_key_encrypted, label) VALUES (?, ?, ?)",
            (provider.lower(), encrypted, label),
        )
        await db.commit()
        key_id = cursor.lastrowid
        if key_id is None:
            raise RuntimeError("Failed to insert API key: no row id returned")
        logger.info(f"Added key id={key_id} provider={provider} label={label}")
        return key_id

    async def list_keys(self, provider: Optional[str] = None) -> List[Dict[str, Any]]:
        db = await get_db()
        if provider:
            cursor = await db.execute(
                "SELECT * FROM api_keys WHERE provider = ? ORDER BY id",
                (provider.lower(),),
            )
        else:
            cursor = await db.execute("SELECT * FROM api_keys ORDER BY id")
        rows = await cursor.fetchall()
        results = []
        for row in rows:
            d = dict(row)
            try:
                plain = decrypt_key(d["api_key_encrypted"])
                d["api_key_masked"] = mask_key(plain)
            except Exception:
                d["api_key_masked"] = "****"
            del d["api_key_encrypted"]
            results.append(d)
        return results

    async def delete_key(self, key_id: int) -> bool:
        db = await get_db()
        cursor = await db.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
        await db.commit()
        return cursor.rowcount > 0

    async def toggle_key(self, key_id: int, enabled: bool) -> bool:
        db = await get_db()
        cursor = await db.execute(
            "UPDATE api_keys SET is_enabled = ? WHERE id = ?",
            (1 if enabled else 0, key_id),
        )
        await db.commit()
        return cursor.rowcount > 0

    # ---- key selection ----

    async def get_keys(self, provider: str) -> Iterator[Tuple[str, int]]:
        """
        A provider's enabled keys as (api_key, key_id), in the order to try them: unknown quota
        first (never used, or reset since), then the most tokens left, then, among keys that
        are used up, the soonest reset. Each key is decrypted only when it is reached.
        """
        db = await get_db()
        cursor = await db.execute(
            f"""
            SELECT id, api_key_encrypted, rate_limit_remaining_tokens AS remaining
            FROM api_keys
            WHERE provider = ? AND is_enabled = 1
            ORDER BY
              CASE WHEN {self._USED_UP} THEN 2 WHEN remaining IS NULL THEN 0 ELSE 1 END,
              CASE WHEN NOT {self._USED_UP} THEN remaining END DESC,
              rate_limit_resets_at ASC NULLS LAST,
              id
            """,
            (provider.lower(),),
        )
        return self._decrypted(await cursor.fetchall())

    async def used_up(self, provider: str) -> bool:
        """True if there are enabled keys, but none can be expected to work before its reset."""
        db = await get_db()
        cursor = await db.execute(
            f"SELECT MIN({self._USED_UP} AND COALESCE(rate_limit_resets_at > ?, 0)) "
            "FROM api_keys WHERE provider = ? AND is_enabled = 1",
            (datetime.now(timezone.utc).isoformat(), provider.lower()),
        )
        return bool((await cursor.fetchone())[0])

    @staticmethod
    def _decrypted(rows) -> Iterator[Tuple[str, int]]:
        for row in rows:
            try:
                api_key = decrypt_key(row["api_key_encrypted"])
            except Exception as e:
                logger.error(
                    "Skipping key id=%s: it cannot be decrypted (%s). Was ENCRYPTION_KEY changed?",
                    row["id"], type(e).__name__,
                )
                continue
            yield api_key, row["id"]

    # ---- rate-limit updates ----

    async def update_rate_limits(self, key_id: int, headers: dict):
        """Parse rate-limit headers from a provider response and update the DB row."""
        parsed = parse_rate_limit_headers(headers)
        if not parsed:
            return
        sets = []
        vals = []
        for col, val in parsed.items():
            sets.append(f"{col} = ?")
            vals.append(val)
        # Compute absolute reset time from the reset duration headers
        reset_dur = parsed.get("rate_limit_reset_tokens") or parsed.get("rate_limit_reset_requests")
        if parsed.get("rate_limit_remaining_requests") == 0:
            # The key has to wait for this one, however soon its tokens are back.
            reset_dur = parsed.get("rate_limit_reset_requests") or reset_dur
        if reset_dur:
            sets.append("rate_limit_resets_at = ?")
            vals.append(_seconds_from_now(parse_duration_to_seconds(reset_dur)))
        sets.append("last_used_at = ?")
        vals.append(datetime.now(timezone.utc).isoformat())
        vals.append(key_id)
        sql = f"UPDATE api_keys SET {', '.join(sets)} WHERE id = ?"
        db = await get_db()
        await db.execute(sql, vals)
        await db.commit()

    async def mark_key_exhausted(self, key_id: int, retry_after: str | None = None):
        """
        Set remaining tokens/requests to 0 for a key. `retry_after` is the 429's Retry-After
        header; without one the reset time already known is kept, or else it is 60s from now.
        """
        seconds = parse_retry_after(retry_after)
        db = await get_db()
        await db.execute(
            """UPDATE api_keys
               SET rate_limit_remaining_tokens = 0,
                   rate_limit_remaining_requests = 0,
                   rate_limit_resets_at = COALESCE(?, rate_limit_resets_at, ?),
                   last_used_at = ?
               WHERE id = ?""",
            (
                None if seconds is None else _seconds_from_now(seconds),
                _seconds_from_now(60),
                datetime.now(timezone.utc).isoformat(),
                key_id,
            ),
        )
        await db.commit()
        logger.warning(f"Key id={key_id} marked as exhausted (retry after: {retry_after})")

    # ---- seeding helper ----

    async def seed_from_env(self):
        """If GROQ_API_KEY env var is set and DB is empty, auto-seed it."""
        if not settings.GROQ_API_KEY:
            return
        db = await get_db()
        cursor = await db.execute(
            "SELECT COUNT(*) as cnt FROM api_keys WHERE provider = 'groq'"
        )
        row = await cursor.fetchone()
        if row is not None and row["cnt"] == 0:
            await self.add_key("groq", settings.GROQ_API_KEY, "env-default")
            logger.info("Seeded GROQ_API_KEY from environment into database.")


    # ---- background sweeper ----

    async def reset_expired_keys(self) -> int:
        """
        Reset keys whose rate_limit_resets_at has passed.
        Sets remaining_tokens and remaining_requests back to NULL
        so they become eligible for selection again.
        Returns the number of keys reset.
        """
        now = datetime.now(timezone.utc).isoformat()
        db = await get_db()
        cursor = await db.execute(
            """UPDATE api_keys
               SET rate_limit_remaining_tokens = NULL,
                   rate_limit_remaining_requests = NULL,
                   rate_limit_resets_at = NULL
               WHERE rate_limit_resets_at IS NOT NULL
                 AND rate_limit_resets_at < ?
                 AND is_enabled = 1""",
            (now,),
        )
        await db.commit()
        if cursor.rowcount > 0:
            logger.info(f"Background sweeper: reset {cursor.rowcount} expired key(s)")
        return cursor.rowcount


# Module-level singleton
key_manager = KeyManager()
