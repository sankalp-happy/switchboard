# Architecture

SwitchBoard is one FastAPI process. It accepts three API shapes, turns each into the same
internal request, and sends that through one pipeline. SQLite holds everything that must
survive a restart. Redis holds only the response cache.

## Request pipeline

`complete()` in `gateway/completions.py` runs every chat request:

```
endpoint ─► prepare ─► limits ─► cache ─► router ─► cache store ─► endpoint
                         │         │        │                         │
                         └─────────┴────────┴──── request log ◄───────┘
```

1. **Guard.** `RequestGuard` in `gateway/main.py` runs before any token is checked. It answers 413
   to a body over 32 MB and 405 to an unknown HTTP method.
2. **Endpoint.** It checks the token (`require_client` in `gateway/auth.py`) and turns the body
   into a `ChatCompletionRequest`.

   | Endpoint | Module |
   |---|---|
   | `POST /v1/chat/completions` | `gateway/completions.py` |
   | `POST /v1/messages` | `gateway/messages.py` |
   | `POST /v1/responses` | `gateway/responses.py` |

3. **Prepare.** `Router.prepare` settles which provider and model are meant, or which alias.
   From here on, two spellings of the same request are the same request.
4. **Limits.** `limits.check` refuses a model the token may not use, and a token that is over its
   rate limit or budget. It sets aside an estimate of what the request will use. See
   [auth.md](auth.md).
5. **Cache.** A hit is returned at once and no provider is called. See [caching.md](caching.md).
6. **Router.** It tries targets and keys until one answers. See
   [routing-and-keys.md](routing-and-keys.md).
7. **Store.** A finished text answer goes into the cache.
8. **Log.** `RequestLog` writes one row, however the request ended, then releases the estimate.
   For a stream this happens when the stream closes.

Any failure becomes a `GatewayError` (`gateway/errors.py`), and each endpoint shows it in the
error format of its own API. After a stream has started, the HTTP status can no longer change, so
a failure becomes an error event inside the stream.

Requests that are malformed or have no valid token never reach `complete()` and are not logged.

`POST /v1/embeddings` (`gateway/models.py`) uses the same limits, router and log, but not the
cache. `GET /v1/models` and `POST /v1/messages/count_tokens` are answered without a log row.

## Modules

| Module | Owns |
|---|---|
| `gateway/main.py` | The app, startup and shutdown, background tasks, `RequestGuard`, `/health`, `/ready`, `/metrics`, `/docs` |
| `gateway/auth.py` | The two guards, `require_admin` and `require_client`, and the `Caller` they identify |
| `gateway/completions.py` | The pipeline, streams, the request log's data, the Chat Completions endpoint |
| `gateway/messages.py` | The Anthropic Messages API: translation, and the native path to Anthropic |
| `gateway/responses.py` | The OpenAI Responses API, by translation |
| `gateway/models.py` | The model list and embeddings |
| `gateway/limits.py` | Rate limits, budgets and allowed models |
| `gateway/errors.py` | `GatewayError`, and passing on a provider's own error |
| `gateway/admin.py` | Provider keys, custom providers, usage, test alert |
| `gateway/admin_clients.py`, `gateway/admin_routing.py`, `gateway/admin_cache.py`, `gateway/admin_analytics.py` | The other `/admin` routes |
| `routing/router.py` | Names, aliases, failover, and which error to report |
| `routing/breaker.py` | One circuit breaker per provider |
| `providers/` | One adapter per API format. See [providers.md](providers.md) |
| `cache/redis_client.py` | The response cache |
| `core/key_manager.py` | Encryption of provider keys, their quota and their order |
| `core/client_keys.py` | Client tokens, stored as hashes |
| `core/routes.py` | Aliases in the database |
| `core/pricing.py` | Prices, and what a request cost |
| `core/request_log.py` | Writing and expiring log rows, and `redact()` |
| `core/alerts.py` | Messages to the operator's webhook |
| `core/database.py` | The SQLite connection, schema and added columns |
| `core/http.py` | The one HTTP client for all provider calls, and its timeouts |
| `core/config.py`, `core/log_format.py`, `core/metrics.py`, `core/schemas.py` | Settings, log format, metric definitions, shared data models |
| `vis/` | The dashboard: static files served by nginx |

`core/` and `cache/` import nothing from `providers/` or `routing/`. `routing/` uses `providers/`,
`core/` and `gateway/errors.py`. `gateway/` uses all of them.

## Startup and shutdown

The `lifespan` function in `gateway/main.py`:

1. Warns about names in `.env` that nothing reads. A setting with an invalid value has already
   stopped the process by now, and so has an empty `ADMIN_TOKENS` or `CLIENT_TOKENS`.
2. Logs an error if `ENCRYPTION_KEY` is unusable. The gateway still starts, but cannot store or
   read provider keys.
3. Creates missing tables and columns.
4. Copies `GROQ_API_KEY` into the database if there is no Groq key yet.
5. Logs an error if `SWITCHBOARD_PROVIDER` is unknown. It may be a custom provider that you add later.
6. Pings Redis. If that fails it logs an error and goes on without the cache.
7. Starts the background tasks.

On shutdown it cancels the tasks and closes the HTTP client and the database.

## Background tasks

Both are in `gateway/main.py`. An error is logged and the loop goes on.

| Task | Every | Does |
|---|---|---|
| `_rate_limit_sweeper` | 5 seconds | Clears the stored quota of enabled keys whose reset time has passed |
| `_usage_bucket_cleanup` | 10 minutes | Deletes per-key usage older than 25 hours, and log rows older than `REQUEST_LOG_RETENTION_DAYS` |

Alerts are not a loop. `alerts.send` starts a short task for each message, so a slow webhook
does not hold up a request.

## Where state lives

| Store | Holds | If it is lost |
|---|---|---|
| SQLite | Provider keys, custom providers, client tokens, aliases, prices, request log, per-key usage | You need a backup. See [deployment.md](deployment.md#backups) |
| Redis | Cached answers | More requests reach the providers |
| Process memory | See below | It starts empty again |

These exist once per process and are empty after a restart:

- requests and tokens per minute of each caller, and the estimates of running requests;
- circuit breakers;
- which alerts were sent recently;
- the price table and the providers' model lists, both only copies;
- pooled connections to providers.

Budgets are not in this list. They are summed from the request log, so they survive a restart.

Because of this state, run **one** gateway process. Several processes would each allow the full
rate limit, each find out about an outage alone, and keep using old prices after a change made
through another one. See [One process only](deployment.md#one-process-only).
