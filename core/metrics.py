"""
Prometheus metrics for Switchboard gateway.
"""

from prometheus_client import Counter, Histogram, Gauge

# --- Cache ---
CACHE_HITS = Counter(
    "switchboard_cache_hits_total",
    "Total number of semantic cache hits",
)
CACHE_MISSES = Counter(
    "switchboard_cache_misses_total",
    "Total number of semantic cache misses",
)

# --- Provider ---
PROVIDER_REQUESTS = Counter(
    "switchboard_provider_requests_total",
    "Total requests sent to LLM providers",
    ["provider", "key_label", "status"],
)
PROVIDER_LATENCY = Histogram(
    "switchboard_provider_latency_seconds",
    "Provider response latency in seconds",
    ["provider"],
    buckets=[0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0],
)

# --- Key rotation ---
KEY_SWITCHES = Counter(
    "switchboard_key_switches_total",
    "Times the router switched to a different API key due to rate limits",
)

# --- Tokens ---
TOKENS_PROCESSED = Counter(
    "switchboard_tokens_processed_total",
    "Total tokens processed",
    ["provider", "key_label", "direction"],
)

# --- Active keys gauge ---
ACTIVE_KEYS = Gauge(
    "switchboard_active_keys",
    "Number of enabled API keys by provider",
    ["provider"],
)

# --- Fallback between providers ---
FALLBACKS = Counter(
    "switchboard_fallbacks_total",
    "Times a request moved on to another target of its route",
    ["from_provider", "to_provider"],
)
BREAKER_OPEN = Gauge(
    "switchboard_breaker_open",
    "1 from when a provider's circuit breaker opens until a request succeeds again",
    ["provider"],
)

# --- Requests, as the request log sees them ---
REQUESTS = Counter(
    "switchboard_requests_total",
    "Requests to /v1 by how they ended",
    ["endpoint", "status", "cache"],
)
# `model` is the name in the price table, never the one the caller sent, so callers
# cannot create new series. Requests without a known price are not in here.
COST_USD = Counter(
    "switchboard_cost_usd_total",
    "Estimated spend in USD",
    ["provider", "model"],
)
TIME_TO_FIRST_TOKEN = Histogram(
    "switchboard_time_to_first_token_seconds",
    "Time until a streamed answer starts, in seconds",
    ["provider"],
    buckets=[0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0],
)
