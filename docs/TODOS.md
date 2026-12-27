# TODOS

Known gaps, each with enough context to start on it. The [root README](../README.md) and
[SECURITY.md](../SECURITY.md) link here.

| Item | Area | Priority | Effort |
|---|---|---|---|
| [Verify against real providers and clients](#verify-against-real-providers-and-clients) | Testing | **P1** | S |
| [Check the similarity threshold](#check-the-similarity-threshold) | Cache | P2 | S |
| [Callers can open a circuit breaker](#callers-can-open-a-circuit-breaker) | Security | P2 | M |
| [Refused requests fill the request log](#refused-requests-fill-the-request-log) | Security | P2 | S |
| [Share limits between processes](#share-limits-between-processes) | Scaling | P3 | L |
| [Make budgets stricter](#make-budgets-stricter) | Limits | P3 | M |
| [Tiered prices](#tiered-prices) | Costs | P3 | M |
| [Quotas per model](#quotas-per-model) | Routing | P3 | M |
| [A token only for metrics](#a-token-only-for-metrics) | Security | P3 | S |
| [Cover the background tasks](#cover-the-background-tasks) | Testing | P3 | S |

Good first contributions: **a token only for metrics** and **cover the background tasks**. Neither
needs credentials.

---

## Testing

### Verify against real providers and clients

**What:** Run the official OpenAI and Anthropic SDKs and Claude Code against the gateway, with a
real key for each provider.

**Why:** The tests simulate every provider, so they check our reading of the vendors'
documentation, not what the vendors do. Claude Code has completed a tool loop, but only against a
pretend provider.

**Context:** Least certain, because the vendors do not document it: how Groq and Google report an
error in the middle of a stream, and where they put usage. `providers/openai_compat.py` accepts
every form we know of. The translations in `gateway/messages.py` and `gateway/responses.py`, and
passing requests through to Anthropic, need the same check. Mark such tests `integration`, so that
they stay opt-in.

**Priority:** P1. **Effort:** S

### Cover the background tasks

**What:** Test the parts of `gateway/main.py` that no test reaches.

**Why:** It is the least covered file, at 77% where all others are at 89% or more (measured with
`pytest --cov` on 2026-12-28). What is missing includes the loops `_rate_limit_sweeper` and
`_usage_bucket_cleanup`. The second one also deletes old request log rows.

**Context:** `tests/test_ops.py` already runs the app's startup and shutdown.

**Priority:** P3. **Effort:** S

## Cache

### Check the similarity threshold

**What:** Measure which questions share an answer at `CACHE_SIMILARITY_THRESHOLD=0.9`, with real
embeddings.

**Why:** The default comes from when the whole prompt was compared. Now it is only the last user
message, as a vector of 768 numbers. A threshold that is too low gives wrong answers, and one that
is too high saves nothing.

**Context:** `RedisCache.get_cached_response` in `cache/redis_client.py`. Collect pairs of questions
that should and should not match, embed them, and compare the similarities. Needs a
`GOOGLE_API_KEY`.

**Priority:** P2. **Effort:** S

## Security

### Callers can open a circuit breaker

**What:** Do not let one caller's requests decide that a provider is down for everyone.

**Why:** Five answers in a row with a 5xx open the provider's breaker for 30 seconds. A caller who
finds a request that makes a provider answer 5xx can cause that on purpose. Aliases then use their
other targets, which may be dearer or worse. Requests are not refused, because a target with an open
breaker is still tried last.

**Context:** `Router._route` in `routing/router.py` and `routing/breaker.py`. One way is to count
failures only when they come from more than one caller.

**Priority:** P2. **Effort:** M

### Refused requests fill the request log

**What:** Limit how many rows a caller can add to `request_log` with requests that are refused.

**Why:** A request over a rate limit or budget still writes a row. A caller with a valid token can
make the database grow by sending requests as fast as it can.

**Context:** `RequestLog.write` in `gateway/completions.py`. Rows are deleted after
`REQUEST_LOG_RETENTION_DAYS`. Counting repeated refusals in one row per minute would keep the
information. Requests without a valid token are not logged.

**Priority:** P2. **Effort:** S

### A token only for metrics

**What:** Add a scope that can read `/metrics` and nothing else.

**Why:** Prometheus holds a full admin token, in `prometheus/scrape_token`. Whoever reads that file
controls the gateway.

**Context:** `gateway/auth.py` has the two existing scopes, and `gateway/main.py` guards `/metrics`
with `require_admin`. `setup.sh` writes the token file.

**Priority:** P3. **Effort:** S

## Limits, costs and routing

### Share limits between processes

**What:** Keep rate limits, amounts held for running requests, and circuit breakers in Redis.

**Why:** They are in the memory of one process. A restart resets them, and a second process would
allow each caller the limit again. Prices are also kept in memory, so a second process would not
notice a change.

**Context:** `gateway/limits.py`, `routing/breaker.py` and `core/pricing.py`. SQLite allows one
writer at a time, so more than one gateway also needs another database. Not worth doing before
someone needs it.

**Priority:** P3. **Effort:** L

### Make budgets stricter

**What:** Offer a way to never exceed a budget or a limit on tokens per minute.

**Why:** Nobody knows the length of a reply in advance. `limits.check` holds back the prompt and at
most 1000 reply tokens for each running request, so longer replies can go over. When a stream is cut
off before the provider reports usage, the tokens are estimated at four bytes each.

**Context:** `REPLY_ESTIMATE` in `gateway/limits.py`. Holding back the full `max_tokens` would be
exact, but clients that always send a large value could then hardly run two requests at once. It
would have to be a choice per token.

**Priority:** P3. **Effort:** M

### Tiered prices

**What:** Support prices that depend on the prompt's length or the lifetime of a prompt cache.

**Why:** Some models cost more for long prompts, and Anthropic charges more for cache entries that
last one hour. The gateway has one price per kind of token, so it reports too little for these.

**Context:** `Price.cost` and `DEFAULT_PRICES` in `core/pricing.py`. The list prices are only a
starting point. Nothing updates them when a vendor changes its prices.

**Priority:** P3. **Effort:** M

### Quotas per model

**What:** Track a provider key's remaining quota for each model.

**Why:** Some providers have separate limits per model. The gateway tracks them per key, so when one
model has used up its quota, an alias also puts off the provider's other models until the reset.

**Context:** `KeyManager.used_up` in `core/key_manager.py` and its use in `Router._route`.

**Priority:** P3. **Effort:** M
