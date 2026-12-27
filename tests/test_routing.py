"""
Tests for the Router — key selection, key switching on 429, all-keys-exhausted.
Uses mocked provider calls and in-memory SQLite.
"""

import os
import tempfile

_tmpdir = tempfile.mkdtemp()
os.environ["SQLITE_DB_PATH"] = os.path.join(_tmpdir, "test_routing.db")

from cryptography.fernet import Fernet

os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["GROQ_API_KEY"] = ""
os.environ["GOOGLE_API_KEY"] = ""
os.environ["ANTHROPIC_API_KEY"] = ""
os.environ["REDIS_URL"] = "redis://localhost:6379/0"

import pytest
import pytest_asyncio
from unittest.mock import AsyncMock, patch, MagicMock
import time
import httpx

from core.database import init_db
from core.key_manager import key_manager
from core.metrics import TOKENS_PROCESSED
from core.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    ChatChoice,
    Usage,
    ProviderResult,
)
from routing.router import Router


def _make_request():
    return ChatCompletionRequest(
        model="llama-3.1-8b-instant",
        messages=[ChatMessage(role="user", content="Hello")],
    )


def _make_provider_result():
    return ProviderResult(
        response=ChatCompletionResponse(
            id="test-1",
            created=int(time.time()),
            model="llama-3.1-8b-instant",
            choices=[
                ChatChoice(
                    index=0,
                    message=ChatMessage(role="assistant", content="Hi!"),
                    finish_reason="stop",
                )
            ],
            usage=Usage(prompt_tokens=5, completion_tokens=3, total_tokens=8),
        ),
        provider="groq",
        latency_ms=150.0,
        rate_limit_headers={
            "x-ratelimit-remaining-tokens": "4900",
            "x-ratelimit-remaining-requests": "29",
        },
    )


def _token_count(provider: str, key_id: int, direction: str) -> float:
    """Return the current token counter for one provider/key/direction series."""
    expected_labels = {
        "provider": provider,
        "key_label": str(key_id),
        "direction": direction,
    }
    for metric in TOKENS_PROCESSED.collect():
        for sample in metric.samples:
            if (
                sample.name == "switchboard_tokens_processed_total"
                and sample.labels == expected_labels
            ):
                return sample.value
    return 0.0


@pytest_asyncio.fixture(autouse=True)
async def setup():
    await init_db()
    # Clean between tests
    from core.database import get_db

    db = await get_db()
    await db.execute("DELETE FROM api_keys")
    await db.commit()
    yield


@pytest.mark.asyncio
async def test_router_picks_key_and_calls_provider():
    """Router should get a key from KeyManager and call the provider."""
    await key_manager.add_key("groq", "gsk_test_key_1", "test1")

    mock_result = _make_provider_result()

    MockProvider = MagicMock()
    with patch.dict("routing.router.BUILT_IN_PROVIDERS", groq=MockProvider):
        router = Router()
        instance = MockProvider.return_value
        instance.generate = AsyncMock(return_value=mock_result)

        result = await router.route_request(_make_request())

        MockProvider.assert_called_once_with(api_key="gsk_test_key_1")
        assert result.response.choices[0].message.content == "Hi!"


@pytest.mark.asyncio
async def test_router_records_token_metrics_by_provider_and_key():
    """Router should attribute input and output tokens to the selected key."""
    key_id = await key_manager.add_key("groq", "gsk_metrics_key", "metrics")
    input_before = _token_count("groq", key_id, "input")
    output_before = _token_count("groq", key_id, "output")

    MockProvider = MagicMock()
    with patch.dict("routing.router.BUILT_IN_PROVIDERS", groq=MockProvider):
        router = Router()
        instance = MockProvider.return_value
        instance.generate = AsyncMock(return_value=_make_provider_result())

        await router.route_request(_make_request())

    assert _token_count("groq", key_id, "input") == input_before + 5
    assert _token_count("groq", key_id, "output") == output_before + 3


@pytest.mark.asyncio
async def test_router_switches_key_on_429():
    """Router should mark key as exhausted on 429 and try next key."""
    await key_manager.add_key("groq", "gsk_key_a", "a")
    await key_manager.add_key("groq", "gsk_key_b", "b")

    mock_result = _make_provider_result()

    # First call raises 429, second succeeds
    mock_response_429 = MagicMock()
    mock_response_429.status_code = 429
    mock_response_429.request = MagicMock()
    error_429 = httpx.HTTPStatusError(
        "rate limited", request=mock_response_429.request, response=mock_response_429
    )

    call_count = 0

    async def side_effect(request):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise error_429
        return mock_result

    MockProvider = MagicMock()
    with patch.dict("routing.router.BUILT_IN_PROVIDERS", groq=MockProvider):
        router = Router()
        instance = MockProvider.return_value
        instance.generate = AsyncMock(side_effect=side_effect)

        result = await router.route_request(_make_request())
        assert result.response.choices[0].message.content == "Hi!"
        assert call_count == 2  # tried twice


@pytest.mark.asyncio
async def test_router_raises_when_all_keys_exhausted():
    """Router should raise when every key returns 429."""
    await key_manager.add_key("groq", "gsk_only_key", "only")

    mock_response_429 = MagicMock()
    mock_response_429.status_code = 429
    mock_response_429.request = MagicMock()
    error_429 = httpx.HTTPStatusError(
        "rate limited", request=mock_response_429.request, response=mock_response_429
    )

    MockProvider = MagicMock()
    with patch.dict("routing.router.BUILT_IN_PROVIDERS", groq=MockProvider):
        router = Router()
        instance = MockProvider.return_value
        instance.generate = AsyncMock(side_effect=error_429)

        with pytest.raises(Exception, match="All API keys exhausted"):
            await router.route_request(_make_request())


@pytest.mark.asyncio
async def test_router_tries_every_key_when_the_best_is_not_first():
    """Best key B (id 2) fails with 503: key A (id 1) must still be tried, once each."""
    key_a = await key_manager.add_key("groq", "gsk_key_a", "a")
    await key_manager.add_key("groq", "gsk_key_b", "b")
    # A has known remaining quota, B has never been used, so B is picked as best.
    await key_manager.update_rate_limits(key_a, {"x-ratelimit-remaining-tokens": "5000"})

    response_503 = httpx.Response(503, request=httpx.Request("POST", "http://groq"))
    error_503 = httpx.HTTPStatusError("down", request=response_503.request, response=response_503)

    MockProvider = MagicMock()
    with patch.dict("routing.router.BUILT_IN_PROVIDERS", groq=MockProvider):
        MockProvider.return_value.generate = AsyncMock(side_effect=error_503)

        with pytest.raises(Exception, match=r"Tried 2 key\(s\)"):
            await Router().route_request(_make_request())

    tried = [call.kwargs["api_key"] for call in MockProvider.call_args_list]
    assert tried == ["gsk_key_b", "gsk_key_a"]
