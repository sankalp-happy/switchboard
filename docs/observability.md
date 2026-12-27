# Observability

| Question | Where to look |
|---|---|
| What happened to this one request? | The [request log](#request-log), by `X-Request-ID` |
| Who spends what, on which model? | [Analytics](#analytics), or the dashboard's Overview tab |
| Is a provider down right now? | `GET /admin/health`, or an [alert](#alerts) |
| How does it develop over time? | [Prometheus](#metrics) and [Grafana](#grafana) |
| Is the gateway itself up? | [`/health` and `/ready`](#health-and-readiness) |

There is no distributed tracing.

## Request log

The table `request_log` gets one row per request to `/v1/chat/completions`, `/v1/responses`,
`/v1/messages` and `/v1/embeddings`. Read it through `GET /admin/requests` or on the Requests tab.
Every column is described in [data-model.md](data-model.md#request_log).

**Prompts and replies are never stored.** Error messages from providers can quote parts of a request
or a key, so anything that looks like a key is removed, and messages are cut to 500 characters.

- A row is written when the request ends. For a stream that is when the last chunk was sent, or the
  client left.
- Requests that are not logged: a missing or wrong token, a body that does not match the schema,
  `/v1/models`, and `/v1/messages/count_tokens`. Also not logged: a `/v1/messages` or `/v1/responses`
  request with a [steering field](auth.md#fields-that-steer-the-provider) the token may not send, and
  a `/v1/responses` request that cannot be translated.
- Other requests that a limit refuses are logged, with status `rejected`.
- If a row cannot be written, the caller still gets the answer and a warning is logged. The request
  is then missing from budgets.
- Every answer has the id in `X-Request-ID`. A caller can send its own id in the same header.
- Rows are kept for `REQUEST_LOG_RETENTION_DAYS`.

### Cost

The cost is calculated once, when the request ends:

| Case | `cost_usd` |
|---|---|
| The model has a price and tokens are known | Tokens × price, with cached and cache-write tokens at their own prices |
| Cache hit | 0. `saved_usd` holds what the answer would have cost |
| Refused, or failed before a provider answered | 0 |
| The model has no price | `null` |
| The provider answered but reported no usage | `null` |

**`null` means unknown, never free.** Sums leave these requests out. `unpriced_requests` in the
analytics counts them.

If a stream is cut off, or its usage is incomplete, missing counts are estimated at 4 bytes of text
per token and `usage_estimated` is 1.

## Prices

Prices are USD per million tokens, in the table `model_prices`. Change them on the Prices tab or with
`PUT /admin/prices`. A change applies to new requests and never to rows already logged.

A new database starts with list prices from the vendors' pages. `DEFAULT_PRICES` in
`core/pricing.py` names the source and the date each was read. **Check them against your own
contract.** Things to know:

- Groq's Llama models are not included, because Groq shows no public price for them.
- `gemini-3.8-flash` and `gemini-3.6-flash` are listed at their price from 2027-01-01.
- The prices of OpenAI models apply only to an added provider that is named `openai`.
- Each model has one flat price. Higher prices for long prompts, and Anthropic's one-hour cache
  writes, are not modelled.

A provider may add a release date to a model's name. `claude-haiku-5-5-20261001` finds the price of
`claude-haiku-5-5`, unless it has a price of its own. No other part of a name is ignored.

## Analytics

`GET /admin/analytics?hours=24` summarises the request log. The dashboard's Overview tab shows it.
The fields are listed in the [API reference](api-reference.md#analytics-requests-and-prices).

- `errors` counts status `error` only. `rejected` is separate. Cancelled requests are only in
  `requests`.
- Token counts include those of cache hits.
- `latency_p50_ms` and `latency_p95_ms` cover successful requests that a provider answered. Cache
  hits and failures would make providers look faster than they are. For a stream, latency is the time
  to its end.
- `by_model` groups by the model that was sent to the provider, so the targets of an alias show up
  separately.
- In the `by_` lists, a `cost_usd` of `null` means that no request in the group had a known cost.

## Metrics

Defined in `core/metrics.py`. They live in the process and start at zero after a restart.

| Metric | Type | Labels | Counts |
|---|---|---|---|
| `switchboard_requests_total` | Counter | `endpoint`, `status`, `cache` | Requests in the request log, by how they ended |
| `switchboard_cost_usd_total` | Counter | `provider`, `model` | Estimated spend. Requests without a known price are missing |
| `switchboard_time_to_first_token_seconds` | Histogram | `provider` | Time until a stream begins, cached ones included |
| `switchboard_cache_hits_total` | Counter | | Answers from the cache |
| `switchboard_cache_misses_total` | Counter | | Cache lookups without a match. Requests that bypass the cache are not counted |
| `switchboard_provider_requests_total` | Counter | `provider`, `key_label`, `status` | Calls to providers. One request can make several |
| `switchboard_provider_latency_seconds` | Histogram | `provider` | Duration of successful calls. For a stream, until its end |
| `switchboard_tokens_processed_total` | Counter | `provider`, `key_label`, `direction` | Tokens as reported by the provider |
| `switchboard_key_switches_total` | Counter | | Times a request moved on to another key of the same provider |
| `switchboard_fallbacks_total` | Counter | `from_provider`, `to_provider` | Times a request moved on to another target of its alias |
| `switchboard_breaker_open` | Gauge | `provider` | 1 from when a circuit breaker opens until a request succeeds again |
| `switchboard_active_keys` | Gauge | `provider` | Enabled keys, **counted at startup only** |

### Labels

- `status` of `switchboard_requests_total` is `success`, `error`, `cancelled` or `rejected`, as in
  the request log.
- `status` of `switchboard_provider_requests_total` is `success`, `rate_limited` (429), `auth_error`
  (401), `server_error` (5xx), `client_error` (another 4xx), `error` (no HTTP answer, or a stream
  that broke) or `cancelled` (the client left during a stream).
- `key_label` is the key's id, not its label. `GET /admin/stats` shows which key it is.
- `direction` is `input` or `output`.
- `model` is the name in the price table, never the text a caller sent. Callers can therefore not
  create new time series.

`switchboard_active_keys` does not change when a key is added, deleted or disabled. For the current
number use `GET /admin/providers`.

`prometheus-fastapi-instrumentator` adds metrics per HTTP route, such as `http_requests_total`.

### The /metrics endpoint

It needs an admin token, because it shows traffic, providers and spend. The dashboard's nginx does
not proxy it.

Prometheus scrapes it every 15 seconds (`prometheus/prometheus.yml`) and reads the token from
`prometheus/scrape_token`. `setup.sh` writes that file from the first `ADMIN_TOKENS` entry.

- If you rotate `ADMIN_TOKENS`, update this file. Otherwise the target page shows 403.
- If the file is missing, Docker creates a folder in its place. Run `./setup.sh`.

## Grafana

Compose sets it up with the data source and one dashboard, `grafana/dashboards/switchboard.json`. Log
in as `admin` with `GRAFANA_ADMIN_PASSWORD`. Anonymous access is off.

| Panel | Shows |
|---|---|
| Cache Hit Rate | Hits as a share of cache lookups |
| Total Request Throughput | Requests to `/v1/chat/completions`, cache hits and provider calls per second |
| Total Requests (counter) | Requests to `/v1/chat/completions` |
| Cache Hits (counter) | `switchboard_cache_hits_total` |
| Provider Latency (p50 / p95 / p99) | `switchboard_provider_latency_seconds` |
| Key Switches (rate limit rotations) | `switchboard_key_switches_total` per hour |
| Active Keys | `switchboard_active_keys` |
| Tokens Processed | `switchboard_tokens_processed_total` per second |
| Cache Hits vs Misses | Both counters per second |
| Spend per Hour | `switchboard_cost_usd_total`, by provider and model |
| Requests by Status | `switchboard_requests_total`, by status |
| Time to First Token (p50 / p95) | `switchboard_time_to_first_token_seconds` |
| Fallbacks | `switchboard_fallbacks_total` |
| Spend (24h) | `switchboard_cost_usd_total` over a day |
| Open Breakers | `switchboard_breaker_open` |

The two panels on `/v1/chat/completions` do not include the other endpoints. "Requests by Status"
does.

The dashboard refers to the data source by its uid, `PBFA97CFB590B2093`. Changing it in
`grafana/provisioning/datasources/prometheus.yml` breaks every panel.

## Alerts

Set `ALERT_WEBHOOK_URL` and the gateway posts `{"text": "..."}` to it when something needs a person
(`core/alerts.py`). This is the format of Slack's incoming webhooks. `POST /admin/alerts/test` sends
a test message.

| Event | Sent when |
|---|---|
| Key disabled | A provider answered 401 to a key |
| No usable key left | A provider has keys, but none is enabled and readable |
| Provider down | Its circuit breaker opens |
| Provider answering again | A request succeeds after that |
| Budget at 80%, budget used up | A client token's next request finds that much spent |

- The same event is sent at most once an hour. A provider that recovers and fails again within the
  hour is therefore not reported twice.
- Each budget message is sent once per period, and again if the budget's amount changes.
- A restart forgets what was sent, so a message can repeat.
- Alerts are sent in the background and do not delay requests. If the webhook does not accept one
  within 10 seconds, a warning is logged. Budget messages are tried again after an hour, when the
  client sends another request. The others are not repeated unless the event happens again.
- Messages contain client names, provider names and key ids. They never contain keys, tokens,
  prompts or a provider's error text.

## Health and readiness

| Route | Answers | Use it for |
|---|---|---|
| `GET /health` | Always 200, with `cache` set to `ok` or `unavailable` | Is the process running? Monitor the `cache` field to notice that Redis is down |
| `GET /ready` | 200, or 503 if the database does not answer | Can it take traffic? The container's healthcheck uses it |
| `GET /admin/health` | The circuit breaker of each provider | Are the providers up? |

The first two need no token. If Redis is down the gateway keeps working without the cache, so
`/ready` does not look at it.

## Response headers

`X-Request-ID`, `X-Cache`, `X-Cache-Type`, `X-Semantic-Similarity`, `X-Provider` and `X-Latency-Ms`
tell a caller what happened to its request. See the
[API reference](api-reference.md#response-headers).

## Logs

Logs go to standard error at level INFO, which cannot be changed by a setting. `LOG_FORMAT=json`
writes one object per line, for uvicorn's own lines too:

```json
{"time": "2026-12-28T10:00:00.000Z", "level": "WARNING", "logger": "switchboard.router", "message": "..."}
```

An `exception` field holds the traceback, if there is one.

| Logger | Notable messages |
|---|---|
| `switchboard.gateway` | Startup problems, failed provider requests, broken streams, clean-up |
| `switchboard.auth` | Rejected tokens, never their value. A failed token lookup |
| `switchboard.admin` | Clients and providers that were added, changed or deleted |
| `switchboard.router` | Key switches, fallbacks, and what each key answered |
| `switchboard.key_manager` | Keys added, used up and reset. Keys that cannot be decrypted |
| `switchboard.client_keys` | A `last_used_at` that could not be saved |
| `switchboard.cache` | Redis or the embedding service not answering |
| `switchboard.request_log` | Rows that could not be written |
| `switchboard.messages`, `switchboard.responses` | Streams that broke. Token counts that had to be estimated |
| `switchboard.models` | Providers whose models could not be listed |
| `switchboard.alerts` | Alerts that could not be delivered |
| `switchboard.database` | Schema creation and added columns |

Most log lines do not carry the request id. To follow one request, use its row in the request log.
