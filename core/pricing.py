"""What a request costs, from the model_prices table (USD per million tokens)."""

import asyncio
import re
from typing import NamedTuple

from core.database import get_db

# List prices for text on each vendor's standard tier, all read on 2026-12-27.
# They are only a starting point: operators change them through /admin/prices.
#
# Only models whose id and price are both on the vendor's page are here. Groq's Llama
# models are missing because Groq shows "contact sales" for them.
DEFAULT_PRICES = [
    # https://console.groq.com/docs/models
    ("groq", "openai/gpt-oss-120b", 0.33, 0.71),
    ("groq", "openai/gpt-oss-20b", 0.17, 0.36),
    ("groq", "openai/gpt-oss-safeguard-20b", 0.17, 0.36),
    ("groq", "qwen/qwen3.8-27b", 0.80, 4.00),
    # https://ai.google.dev/gemini-api/docs/pricing
    ("google", "gemini-4-carbon", 4.00, 20.00),
    ("google", "gemini-4-neon", 3.00, 15.00),
    ("google", "gemini-4-hydrogen", 1.50, 7.50),
    ("google", "gemini-helium", 1.50, 7.50),
    # These two are half price until 2026-12-31. This is the price from 2027-01-01.
    ("google", "gemini-3.8-flash", 1.50, 7.50),
    ("google", "gemini-3.6-flash", 1.50, 7.50),
    # Base tier. Prompts over 200k tokens cost 4.00 / 18.00.
    ("google", "gemini-3.1-pro-preview", 2.00, 12.00),
    ("google", "gemini-3-flash-preview", 0.50, 3.00),
    ("google", "gemini-3.5-flash-lite", 0.30, 2.50),
    ("google", "gemini-3.1-flash-lite", 0.25, 1.50),
    ("google", "gemini-2.5-flash-lite", 0.10, 0.40),
    # https://platform.claude.com/docs/en/about-claude/pricing
    ("anthropic", "claude-fable-5-2", 8.00, 40.00),
    ("anthropic", "claude-opus-5-6", 4.00, 20.00),
    ("anthropic", "claude-sonnet-5-6", 2.00, 10.00),
    # Base tier. Prompts over 100k tokens cost 0.50 / 2.50.
    ("anthropic", "claude-haiku-5-5", 0.10, 0.50),
]

# Full dates only. Shorter suffixes such as -0905 look the same as version numbers and
# context sizes, and a wrong match would be a wrong price.
_DATE_SUFFIX = re.compile(r"-20\d\d-?(0[1-9]|1[0-2])-?(0[1-9]|[12]\d|3[01])$")


class Price(NamedTuple):
    model: str  # as stored, which can be shorter than the name it was looked up by
    input_per_mtok: float
    output_per_mtok: float

    def cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        # ponytail: one flat price per direction. Prompt-cache discounts and context-size
        # tiers are ignored; add columns to model_prices if they start to matter.
        return (
            prompt_tokens * self.input_per_mtok + completion_tokens * self.output_per_mtok
        ) / 1_000_000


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
        if (await cursor.fetchone())[0] < 1:
            # Once per database, so prices an operator changed or deleted stay that way.
            await db.executemany(
                "INSERT OR IGNORE INTO model_prices VALUES (?, ?, ?, ?)", DEFAULT_PRICES
            )
            await db.execute("PRAGMA user_version = 1")
            await db.commit()
        cursor = await db.execute(
            "SELECT provider, model, input_per_mtok, output_per_mtok FROM model_prices"
        )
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
    provider: str, model: str, prompt_tokens: int, completion_tokens: int
) -> float | None:
    """USD, or None if no price is known. Unknown is never the same as free."""
    price = await find(provider, model)
    return price.cost(prompt_tokens, completion_tokens) if price else None


async def list_prices() -> list[dict]:
    return [
        {"provider": provider, **price._asdict()}
        for (provider, _), price in sorted((await _all()).items())
    ]


async def set_price(provider: str, model: str, input_per_mtok: float, output_per_mtok: float):
    await _write(
        "INSERT OR REPLACE INTO model_prices (provider, model, input_per_mtok, output_per_mtok) "
        "VALUES (?, ?, ?, ?)",
        (provider, model, input_per_mtok, output_per_mtok),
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
