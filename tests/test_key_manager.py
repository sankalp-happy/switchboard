"""
Tests for KeyManager — CRUD, encryption round-trip, rate-limit parsing, key selection.
Uses an in-memory SQLite database (overrides SQLITE_DB_PATH).
"""

import os
import httpx
import pytest
import pytest_asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

# Override DB path BEFORE importing anything that reads settings
_tmpdir = tempfile.mkdtemp()
os.environ["SQLITE_DB_PATH"] = os.path.join(_tmpdir, "test.db")
os.environ["ENCRYPTION_KEY"] = "VGVzdEtleUZvclN3aXRjaGJvYXJkMTIzNDU2Nzg5MA=="  # test key

# Now we need a valid Fernet key — generate one deterministically
from cryptography.fernet import Fernet

_test_fernet_key = Fernet.generate_key().decode()
os.environ["ENCRYPTION_KEY"] = _test_fernet_key

from core.database import get_db, init_db
from core.key_manager import (
    KeyManager,
    encrypt_key,
    decrypt_key,
    mask_key,
    parse_duration_to_seconds,
    parse_rate_limit_headers,
)
from providers.base import rate_limit_headers


@pytest_asyncio.fixture(autouse=True)
async def setup_db():
    """Initialize a fresh DB and clean between tests."""
    await init_db()
    from core.database import get_db
    db = await get_db()
    await db.execute("DELETE FROM api_keys")
    await db.execute("DELETE FROM provider_config")
    await db.commit()
    yield


@pytest.fixture
def km():
    return KeyManager()


# ---- Encryption round-trip ----

def test_encrypt_decrypt_roundtrip():
    original = "gsk_abc123testkey456"
    encrypted = encrypt_key(original)
    assert encrypted != original
    decrypted = decrypt_key(encrypted)
    assert decrypted == original


def test_mask_key():
    assert mask_key("gsk_abcdefghijklmnop") == "gsk_...mnop"
    assert mask_key("short") == "****"


# ---- Rate-limit header parsing ----

def test_parse_rate_limit_headers():
    headers = {
        "x-ratelimit-remaining-tokens": "5000",
        "x-ratelimit-remaining-requests": "28",
        "x-ratelimit-reset-tokens": "1m30s",
        "x-ratelimit-reset-requests": "2s",
    }
    parsed = parse_rate_limit_headers(headers)
    assert parsed["rate_limit_remaining_tokens"] == 5000
    assert parsed["rate_limit_remaining_requests"] == 28
    assert parsed["rate_limit_reset_tokens"] == "1m30s"
    assert parsed["rate_limit_reset_requests"] == "2s"


def test_parse_rate_limit_headers_empty():
    assert parse_rate_limit_headers({}) == {}


# ---- CRUD ----

@pytest.mark.asyncio
async def test_add_and_list_keys(km):
    key_id = await km.add_key("groq", "gsk_test_key_12345", "test-label")
    assert isinstance(key_id, int)

    keys = await km.list_keys()
    assert len(keys) >= 1
    found = [k for k in keys if k["id"] == key_id]
    assert len(found) == 1
    assert found[0]["provider"] == "groq"
    assert found[0]["label"] == "test-label"
    assert "api_key_masked" in found[0]
    assert "api_key_encrypted" not in found[0]


@pytest.mark.asyncio
async def test_list_keys_by_provider(km):
    await km.add_key("groq", "gsk_key1", "k1")
    await km.add_key("openai", "sk_key2", "k2")

    groq_keys = await km.list_keys(provider="groq")
    assert all(k["provider"] == "groq" for k in groq_keys)

    openai_keys = await km.list_keys(provider="openai")
    assert all(k["provider"] == "openai" for k in openai_keys)


@pytest.mark.asyncio
async def test_delete_key(km):
    key_id = await km.add_key("groq", "gsk_delete_me", "del")
    assert await km.delete_key(key_id) is True
    assert await km.delete_key(key_id) is False  # already deleted


@pytest.mark.asyncio
async def test_toggle_key(km):
    key_id = await km.add_key("groq", "gsk_toggle_me", "tog")
    assert await km.toggle_key(key_id, False) is True

    keys = await km.list_keys()
    found = [k for k in keys if k["id"] == key_id]
    assert found[0]["is_enabled"] == 0

    assert await km.toggle_key(key_id, True) is True


# ---- Key selection ----

async def _set(key_id, **columns):
    db = await get_db()
    for column, value in columns.items():
        await db.execute(f"UPDATE api_keys SET {column} = ? WHERE id = ?", (value, key_id))
    await db.commit()


async def _row(key_id):
    db = await get_db()
    return await (await db.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,))).fetchone()


def _seconds_until(timestamp):
    return (datetime.fromisoformat(timestamp) - datetime.now(timezone.utc)).total_seconds()


@pytest.mark.asyncio
async def test_get_keys_without_any(km):
    await km.toggle_key(await km.add_key("groq", "gsk_disabled"), False)
    assert list(await km.get_keys("groq")) == []


@pytest.mark.asyncio
async def test_get_keys_order(km):
    names = ["resets_late", "low", "resets_soon", "high", "unused"]
    ids = {name: await km.add_key("groq", name) for name in names}
    await _set(ids["low"], rate_limit_remaining_tokens=500)
    await _set(ids["high"], rate_limit_remaining_tokens=9000)
    # As text, "10m0s" sorts before "9s", and 90 tokens left must not beat an earlier reset.
    await _set(ids["resets_late"], rate_limit_remaining_tokens=90,
               rate_limit_reset_tokens="10m0s", rate_limit_resets_at="2026-01-31T12:10:00+00:00")
    await _set(ids["resets_soon"], rate_limit_remaining_tokens=0,
               rate_limit_reset_tokens="9s", rate_limit_resets_at="2026-01-31T12:00:09+00:00")

    keys = list(await km.get_keys("groq"))

    assert keys == [
        (n, ids[n]) for n in ("unused", "high", "low", "resets_soon", "resets_late")]


@pytest.mark.asyncio
async def test_get_keys_decrypts_lazily_and_skips_broken_keys(km, monkeypatch, caplog):
    broken = await km.add_key("groq", "gsk_broken")
    await _set(broken, api_key_encrypted="not a fernet token")
    for name in ("gsk_a", "gsk_b"):
        await km.add_key("groq", name)
    decrypted = []

    def spy(token):
        decrypted.append(token)
        return decrypt_key(token)

    monkeypatch.setattr("core.key_manager.decrypt_key", spy)
    keys = await km.get_keys("groq")
    assert decrypted == []
    assert next(keys)[0] == "gsk_a"
    assert len(decrypted) == 2  # the broken one and gsk_a, not gsk_b
    assert f"Skipping key id={broken}" in caplog.text


# ---- Reset times ----

@pytest.mark.parametrize("text, seconds", [
    ("1h2m3s", 3723), ("7m12s", 432), ("500ms", 0.5), ("2h", 7200), ("1m30.5s", 90.5),
    ("59m59s", 3599), ("30", 30), ("1.5", 1.5), ("0s", 0), ("0", 0), ("soon", 60), ("-5s", 60),
])
def test_parse_duration(text, seconds):
    assert parse_duration_to_seconds(text) == pytest.approx(seconds)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after, seconds", [
    ("7", 7),
    (format_datetime(datetime.now(timezone.utc) + timedelta(hours=1), usegmt=True), 3600),
    (None, 900),  # keeps the reset time that is already known
    ("garbage", 900),
    ("9" * 400, 30 * 86400),  # must not overflow
])
async def test_mark_key_exhausted_honours_retry_after(km, retry_after, seconds):
    key_id = await km.add_key("groq", "k")
    known = datetime.now(timezone.utc) + timedelta(seconds=900)
    await _set(key_id, rate_limit_resets_at=known.isoformat())
    await km.mark_key_exhausted(key_id, retry_after)
    resets_at = (await _row(key_id))["rate_limit_resets_at"]
    assert _seconds_until(resets_at) == pytest.approx(seconds, abs=60 if seconds == 3600 else 3)


@pytest.mark.asyncio
async def test_anthropic_quota_is_tracked(km):
    reset = (datetime.now(timezone.utc) + timedelta(seconds=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    headers = rate_limit_headers(httpx.Response(200, headers={
        "anthropic-ratelimit-requests-limit": "50",
        "anthropic-ratelimit-requests-remaining": "49",
        "anthropic-ratelimit-requests-reset": "not a date",
        "anthropic-ratelimit-tokens-remaining": "38000",
        "anthropic-ratelimit-tokens-reset": reset,
        "request-id": "req_1",
    }))
    key_id = await km.add_key("anthropic", "k")
    await km.update_rate_limits(key_id, headers)

    row = await _row(key_id)
    assert row["rate_limit_remaining_tokens"] == 38000
    assert row["rate_limit_remaining_requests"] == 49
    assert _seconds_until(row["rate_limit_resets_at"]) == pytest.approx(90, abs=3)
    assert set(headers) == {
        "x-ratelimit-limit-requests", "x-ratelimit-remaining-requests",
        "x-ratelimit-remaining-tokens", "x-ratelimit-reset-tokens"}


@pytest.mark.asyncio
async def test_mark_key_exhausted(km):
    key_id = await km.add_key("groq", "gsk_exhaust_me", "exhaust")
    await km.mark_key_exhausted(key_id)

    from core.database import get_db

    db = await get_db()
    cursor = await db.execute(
        "SELECT rate_limit_remaining_tokens FROM api_keys WHERE id = ?", (key_id,)
    )
    row = await cursor.fetchone()
    assert row["rate_limit_remaining_tokens"] == 0


@pytest.mark.asyncio
async def test_update_rate_limits(km):
    key_id = await km.add_key("groq", "gsk_ratelimit", "rl")
    headers = {
        "x-ratelimit-remaining-tokens": "4500",
        "x-ratelimit-remaining-requests": "22",
        "x-ratelimit-reset-tokens": "30s",
    }
    await km.update_rate_limits(key_id, headers)

    from core.database import get_db

    db = await get_db()
    cursor = await db.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,))
    row = await cursor.fetchone()
    assert row["rate_limit_remaining_tokens"] == 4500
    assert row["rate_limit_remaining_requests"] == 22
    assert row["last_used_at"] is not None


@pytest.mark.asyncio
async def test_a_key_without_requests_left_is_used_up(km):
    spent, healthy = await km.add_key("groq", "a"), await km.add_key("groq", "b")
    await km.update_rate_limits(spent, {
        "x-ratelimit-remaining-tokens": "9000", "x-ratelimit-reset-tokens": "1s",
        "x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "2h"})
    await km.update_rate_limits(healthy, {
        "x-ratelimit-remaining-tokens": "500", "x-ratelimit-remaining-requests": "5"})
    assert [key_id for _, key_id in await km.get_keys("groq")] == [healthy, spent]
    assert _seconds_until((await _row(spent))["rate_limit_resets_at"]) == pytest.approx(7200, abs=3)
    assert not await km.used_up("groq")
    await km.toggle_key(healthy, enabled=False)
    assert await km.used_up("groq")
    assert not await km.used_up("nobody")
