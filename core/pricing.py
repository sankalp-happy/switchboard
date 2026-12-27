"""What a request costs, from the model_prices table (USD per million tokens)."""

import asyncio
import re
from typing import NamedTuple

from core.database import get_db

# List prices for text on each vendor's standard tier, read on 2026-12-27 (OpenAI: 2026-12-28).
# They are only a starting point: operators change them through /admin/prices.
#
# Only models whose id and price are both on the vendor's page are here. Groq's Llama
# models are missing because Groq shows "contact sales" for them.
# (provider, model, input, output, cached input, cache write). None: the vendor lists no such
# price, and those tokens are charged as normal input.
DEFAULT_PRICES = [
    # https://console.groq.com/docs/models, and /docs/prompt-caching: cached input is half price.
    ("groq", "openai/gpt-oss-120b", 0.33, 0.71, 0.165, None),
    ("groq", "openai/gpt-oss-20b", 0.17, 0.36, 0.085, None),
    ("groq", "openai/gpt-oss-safeguard-20b", 0.17, 0.36, 0.085, None),
    ("groq", "qwen/qwen3.8-27b", 0.80, 4.00, None, None),
    # https://ai.google.dev/gemini-api/docs/pricing
    # From 2027-01-12 Gemini 4 also charges 1.25x input for cache writes.
    ("google", "gemini-4-carbon", 4.00, 20.00, 0.20, None),
    ("google", "gemini-4-neon", 3.00, 15.00, 0.15, None),
    ("google", "gemini-4-hydrogen", 1.50, 7.50, 0.075, None),
    ("google", "gemini-helium", 1.50, 7.50, 0.075, None),
    # These two are half price until 2026-12-31. This is the price from 2027-01-01.
    ("google", "gemini-3.8-flash", 1.50, 7.50, 0.15, None),
    ("google", "gemini-3.6-flash", 1.50, 7.50, 0.15, None),
    # Base tier. Prompts over 200k tokens cost 4.00 / 18.00.
    ("google", "gemini-3.1-pro-preview", 2.00, 12.00, 0.20, None),
    ("google", "gemini-3-flash-preview", 0.50, 3.00, 0.05, None),
    ("google", "gemini-3.5-flash-lite", 0.30, 2.50, 0.03, None),
    ("google", "gemini-3.1-flash-lite", 0.25, 1.50, 0.025, None),
    ("google", "gemini-2.5-flash-lite", 0.10, 0.40, 0.01, None),
    # https://developers.openai.com/api/docs/pricing, for a custom provider named `openai`.
    # Base tier: from GPT-6.3 down to GPT-5.5, prompts over 272k tokens cost 2x input and 1.5x
    # output. Cache writes are the 30-minute price.
    ("openai", "gpt-6.3-astra", 8.00, 40.00, 0.40, 10.00),
    ("openai", "gpt-6.2-sol", 2.00, 10.00, 0.10, 2.50),
    ("openai", "gpt-6.1-terra", 1.00, 5.00, 0.05, 1.25),
    ("openai", "gpt-6-luna", 0.10, 0.50, 0.01, 0.125),
    ("openai", "gpt-5.6-sol", 5.00, 30.00, 0.50, 6.25),
    ("openai", "gpt-5.6-terra", 2.00, 12.00, 0.20, 2.50),
    ("openai", "gpt-5.6-luna", 0.20, 1.20, 0.02, 0.25),
    ("openai", "gpt-5.5", 5.00, 30.00, 0.50, None),
    ("openai", "gpt-5.4-mini", 0.75, 4.50, 0.075, None),
    # Embeddings have no output tokens.
    ("openai", "text-embedding-3-small", 0.02, 0.0, None, None),
    ("openai", "text-embedding-3-large", 0.13, 0.0, None, None),
    ("openai", "text-embedding-ada-002", 0.10, 0.0, None, None),
    # https://platform.claude.com/docs/en/about-claude/pricing
    # Cache writes are the 5-minute price.
    ("anthropic", "claude-fable-5-2", 8.00, 40.00, 0.20, 10.00),
    ("anthropic", "claude-opus-5-6", 4.00, 20.00, 0.20, 5.00),
    ("anthropic", "claude-sonnet-5-6", 2.00, 10.00, 0.10, 2.50),
    # Base tier. Prompts over 100k tokens cost 0.50 / 2.50.
    ("anthropic", "claude-haiku-5-5", 0.10, 0.50, 0.01, 0.125),
]

# Full dates only. Shorter suffixes such as -0905 look the same as version numbers and
# context sizes, and a wrong match would be a wrong price.
_DATE_SUFFIX = re.compile(r"-20\d\d-?(0[1-9]|1[0-2])-?(0[1-9]|[12]\d|3[01])$")


class Price(NamedTuple):
    model: str  # as stored, which can be shorter than the name it was looked up by
    input_per_mtok: float
    output_per_mtok: float
    cached_input_per_mtok: float | None = None  # None: the same as input_per_mtok
    cache_write_per_mtok: float | None = None

    def cost(
        self, prompt_tokens: int, completion_tokens: int,
        cached_tokens: int = 0, cache_write_tokens: int = 0,
    ) -> float:
        """`prompt_tokens` is the total, including the cached and the written ones."""
        # ponytail: one flat price per kind of token. Context-size tiers and Anthropic's dearer
        # one-hour cache writes (2x input, not 1.25x) are ignored; add columns to model_prices
        # if they start to matter.
        cached = min(cached_tokens, prompt_tokens)
        written = min(cache_write_tokens, prompt_tokens - cached)
        full = self.input_per_mtok
        cached_price = full if self.cached_input_per_mtok is None else self.cached_input_per_mtok
        write_price = full if self.cache_write_per_mtok is None else self.cache_write_per_mtok
        return (
            (prompt_tokens - cached - written) * full
            + cached * cached_price
            + written * write_price
            + completion_tokens * self.output_per_mtok
        ) / 1_000_000


_COLUMNS = ", ".join(("provider", *Price._fields))

# ponytail: per process, so a second worker would miss changes. The gateway runs one.
_prices: dict[tuple[str, str], Price] | None = None
# Held by writers too, so a slow first load cannot put back what a write just replaced.
_lock = asyncio.Lock()


async def _load() -> dict[tuple[str, str], Price]:
    """Call with the lock held."""
    global _prices
    if _prices is None:
        db = await get_db()
        cursor = await db.execute("PRAGMA user_version")
        seeded = (await cursor.fetchone())[0]
        # Each once per database, so prices an operator changed or deleted stay that way.
        if seeded < 1:
            await db.executemany(
                f"INSERT OR IGNORE INTO model_prices ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?)",
                DEFAULT_PRICES,
            )
        elif seeded < 2:
            # Seeded before there were prompt-cache prices. They only belong next to the list
            # prices they were published with.
            await db.executemany(
                "UPDATE model_prices SET cached_input_per_mtok = ?5, cache_write_per_mtok = ?6 "
                "WHERE provider = ?1 AND model = ?2 "
                "AND input_per_mtok = ?3 AND output_per_mtok = ?4",
                DEFAULT_PRICES,
            )
        if seeded < 2:
            await db.execute("PRAGMA user_version = 2")
            await db.commit()
        cursor = await db.execute(f"SELECT {_COLUMNS} FROM model_prices")
        _prices = {
            (row["provider"], row["model"]): Price(*tuple(row)[1:])
            for row in await cursor.fetchall()
        }
    return _prices


async def _all() -> dict[tuple[str, str], Price]:
    if _prices is not None:
        return _prices
    async with _lock:
        return await _load()


async def find(provider: str | None, model: str | None) -> Price | None:
    """The price of a model, also when the provider added a release date to its name."""
    if not provider or not model:
        return None
    prices = await _all()
    return prices.get((provider, model)) or prices.get((provider, _DATE_SUFFIX.sub("", model)))


async def cost(
    provider: str, model: str, prompt_tokens: int, completion_tokens: int,
    cached_tokens: int = 0, cache_write_tokens: int = 0,
) -> float | None:
    """USD, or None if no price is known. Unknown is never the same as free."""
    price = await find(provider, model)
    if not price:
        return None
    return price.cost(prompt_tokens, completion_tokens, cached_tokens, cache_write_tokens)


async def list_prices() -> list[dict]:
    return [
        {"provider": provider, **price._asdict()}
        for (provider, _), price in sorted((await _all()).items())
    ]


async def set_price(
    provider: str, model: str, input_per_mtok: float, output_per_mtok: float,
    cached_input_per_mtok: float | None = None, cache_write_per_mtok: float | None = None,
):
    await _write(
        f"INSERT OR REPLACE INTO model_prices ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?)",
        (provider, model, input_per_mtok, output_per_mtok,
         cached_input_per_mtok, cache_write_per_mtok),
    )


async def delete_price(provider: str, model: str) -> bool:
    """Returns False if there was no such price."""
    return await _write(
        "DELETE FROM model_prices WHERE provider = ? AND model = ?", (provider, model)
    ) > 0


async def _write(sql: str, params: tuple) -> int:
    global _prices
    async with _lock:
        await _load()  # the defaults must be in before the first change, not after it
        db = await get_db()
        try:
            cursor = await db.execute(sql, params)
            await db.commit()
            return cursor.rowcount
        finally:
            _prices = None
