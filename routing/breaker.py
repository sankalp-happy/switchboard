"""
Circuit breakers: stop sending requests to a provider that is down.

    closed ──BREAKER_FAILURES in a row──► open ──cooldown──► half open ──success──► closed
                                           ▲                     │
                                           └──────failure────────┘

ponytail: kept in memory, so each gateway process learns about an outage by itself. Move the
state to Redis if many processes ever serve one deployment.
"""

import time
from contextlib import contextmanager

from core import alerts
from core.config import settings
from core.metrics import BREAKER_OPEN


class Breaker:
    def __init__(self, provider: str):
        self.provider = provider
        self.failures = 0  # in a row
        self._retry_at: float | None = None  # None while closed
        self._probe: object | None = None  # the one request let through while half open

    @property
    def retry_in(self) -> float:
        return max(0.0, (self._retry_at or 0.0) - time.monotonic())

    @property
    def state(self) -> str:
        if self._retry_at is None:
            return "closed"
        return "open" if self.retry_in else "half_open"

    def allows(self) -> bool:
        state = self.state
        return state == "closed" or (state == "half_open" and self._probe is None)

    @contextmanager
    def request(self):
        """Wrap each upstream call. A probe ends with it, even if nobody reports a result."""
        token = object()
        if self.state == "half_open" and self._probe is None:
            self._probe = token
        try:
            yield
        finally:
            if self._probe is token:
                self._probe = None

    def succeeded(self) -> None:
        if self._retry_at is not None:
            alerts.send(f"recovered:{self.provider}",
                        f'Provider "{self.provider}" is answering again. If it goes down again '
                        "within an hour of the last alert, there will be no new one.")
        self.failures = 0
        self._retry_at = self._probe = None
        BREAKER_OPEN.labels(provider=self.provider).set(0)

    def failed(self) -> None:
        self.failures += 1
        if self.failures >= settings.BREAKER_FAILURES:
            if self._retry_at is None:
                alerts.send(
                    f"down:{self.provider}",
                    f'Provider "{self.provider}" is down: {self.failures} requests in a row '
                    "failed. Routes use their other targets until it recovers.",
                )
            self._retry_at = time.monotonic() + settings.BREAKER_COOLDOWN_SECONDS
            BREAKER_OPEN.labels(provider=self.provider).set(1)


class _Breakers(dict):
    def __missing__(self, provider: str) -> Breaker:
        self[provider] = Breaker(provider)
        return self[provider]


breakers = _Breakers()
