"""Alerts to the operator's webhook: what triggers one, how often, and what must not leak."""

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from pydantic import ValidationError

from core import alerts, client_keys
from core.config import Settings, settings
from core.schemas import ChatCompletionRequest
from gateway import limits
from gateway.auth import Caller
from gateway.errors import GatewayError
from routing.breaker import Breaker

HOOK = "https://hooks.test/services/hook-secret"
CHAT = {"model": "llama", "provider": "groq", "messages": [{"role": "user", "content": "my prompt"}]}


class Webhook:
    def __init__(self):
        self.texts = []
        self.status = 200
        self.provider = lambda request: httpx.Response(500)

    async def __call__(self, request):
        if request.url.host != "hooks.test":
            return self.provider(request)
        self.texts.append(json.loads(request.content)["text"])
        if isinstance(self.status, Exception):
            raise self.status
        return httpx.Response(self.status)

    async def received(self):
        """Everything posted since the last call."""
        while alerts._tasks:
            await asyncio.gather(*alerts._tasks)
        texts, self.texts = self.texts, []
        return texts


@pytest_asyncio.fixture
async def hook(monkeypatch, mock_upstream, clean_db):
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", HOOK)
    alerts._quiet_until.clear()
    webhook = Webhook()
    mock_upstream(webhook)
    yield webhook
    await webhook.received()
    alerts._quiet_until.clear()


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(alerts, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


@pytest.mark.asyncio
async def test_refused_keys_are_reported_without_the_key_or_the_providers_words(
    hook, admin_client
):
    hook.provider = lambda request: httpx.Response(401, json={"error": {"message": "bad gsk-one"}})
    for key in ("gsk-one", "gsk-two"):
        await admin_client.post("/admin/keys", json={"provider": "groq", "api_key": key})
    for _ in range(2):
        assert (await admin_client.post("/v1/chat/completions", json=CHAT)).status_code >= 500

    first, second, keyless = await hook.received()
    assert first.startswith("Key ") and '"groq" was disabled' in first and first != second
    assert 'Provider "groq" has no usable key left' in keyless
    assert not any(secret in first + second + keyless for secret in ("gsk-", "bad", "my prompt"))


@pytest.mark.asyncio
async def test_a_provider_that_was_never_set_up_is_not_reported(hook, admin_client):
    assert (await admin_client.post("/v1/chat/completions", json=CHAT)).status_code == 503
    assert await hook.received() == []


@pytest.mark.asyncio
async def test_a_breaker_reports_only_its_changes(hook):
    breaker = Breaker("groq")
    breaker.succeeded()
    for _ in range(settings.BREAKER_FAILURES + 3):
        breaker.failed()
    [down] = await hook.received()
    assert 'Provider "groq" is down' in down
    breaker.succeeded()
    breaker.succeeded()
    [text] = await hook.received()
    assert text.startswith('Provider "groq" is answering again.')


@pytest.mark.asyncio
async def test_the_same_event_is_sent_once_an_hour(hook, clock):
    alerts.send("a", "1")
    alerts.send("a", "2")
    alerts.send("b", "3")
    assert await hook.received() == ["1", "3"]
    clock[0] += alerts.REPEAT_SECONDS
    alerts.send("a", "4")
    assert await hook.received() == ["4"]


@pytest.mark.asyncio
async def test_memory_is_bounded(hook, monkeypatch):
    monkeypatch.setattr(alerts, "MAX_EVENTS", 3)
    for n in range(10):
        alerts.send(str(n), "x")
    assert list(alerts._quiet_until) == ["7", "8", "9"]


@pytest.mark.asyncio
async def test_budget_thresholds_are_sent_once_per_period(hook, clock, monkeypatch):
    spent = [7.9]

    async def period_spend(key_id, period):
        return spent[0]

    async def find(provider, model):
        return limits.pricing.Price("m", 0, 0)

    monkeypatch.setattr(client_keys, "period_spend", period_spend)
    monkeypatch.setattr(limits.pricing, "find", find)
    caller = Caller(id="key:1", name="<!channel> & co", client_key_id=1, budget_usd=10.0,
                    budget_period="month")

    async def check():
        clock[0] += 2 * alerts.REPEAT_SECONDS
        limits.release(caller, await limits.check(caller, ChatCompletionRequest(**CHAT)))
        return await hook.received()

    assert await check() == []
    spent[0] = 8.0
    hook.status = 500  # not delivered, so it is tried again
    assert len(await check()) == 1
    hook.status = 200
    assert await check() == [
        'Client "&lt;!channel&gt; &amp; co" has used over 80% of its budget of $10 '
        "for this month (UTC)."]
    assert await check() == []
    spent[0] = 10.0
    for expected in (1, 0):
        with pytest.raises(GatewayError):
            await check()
        texts = await hook.received()
        assert len(texts) == expected and all("used up its budget" in text for text in texts)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, httpx.ConnectError(f"cannot reach {HOOK}")])
async def test_a_failing_webhook_is_logged_without_its_url(hook, caplog, status):
    caplog.set_level(logging.INFO)
    hook.status = status
    alerts.send("a", "text")
    await hook.received()
    assert "Could not send an alert" in caplog.text
    assert "hook-secret" not in caplog.text


@pytest.mark.asyncio
async def test_a_slow_webhook_does_not_delay_a_request(hook, admin_client, monkeypatch):
    release = asyncio.Event()

    async def slow(text):
        await release.wait()

    monkeypatch.setattr(alerts, "post", slow)
    hook.provider = lambda request: httpx.Response(401)
    await admin_client.post("/admin/keys", json={"provider": "groq", "api_key": "gsk-one"})
    await asyncio.wait_for(admin_client.post("/v1/chat/completions", json=CHAT), 5)
    assert alerts._tasks  # still waiting, and the request is over
    release.set()


@pytest.mark.asyncio
async def test_the_test_endpoint_says_whether_the_webhook_accepted(
    hook, admin_client, client_scope_client, caplog, monkeypatch
):
    caplog.set_level(logging.INFO)
    assert (await admin_client.post("/admin/alerts/test")).status_code == 200
    assert len(await hook.received()) == 1
    hook.status = 404
    refused = await admin_client.post("/admin/alerts/test")
    assert refused.status_code == 502 and "404" in refused.text
    assert "hook-secret" not in refused.text + caplog.text
    assert (await client_scope_client.post("/admin/alerts/test")).status_code == 403
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "")
    assert (await admin_client.post("/admin/alerts/test")).status_code == 400


@pytest.mark.asyncio
async def test_nothing_happens_without_a_webhook(hook, monkeypatch):
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "")
    alerts.send("a", "text")
    assert not alerts._tasks and not alerts._quiet_until


def test_the_url_must_be_http(monkeypatch):
    for url in ("", HOOK, "http://localhost:9/x"):
        assert Settings(_env_file=None, ALERT_WEBHOOK_URL=url).ALERT_WEBHOOK_URL == url
    for url in ("hooks.test/hook-secret", "ftp://hooks.test/hook-secret", "https:///hook-secret"):
        with pytest.raises(ValidationError) as error:
            Settings(_env_file=None, ALERT_WEBHOOK_URL=url)
        assert "hook-secret" not in str(error.value)
