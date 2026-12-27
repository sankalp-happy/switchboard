# Architecture

## Components

| Component | Module | Responsibility |
|---|---|---|
| Gateway app | `gateway/main.py` | FastAPI app, lifespan, the completion route, `/health`, docs routes, metrics mount |
| Auth | `gateway/auth.py` | Two-scope bearer authentication, fail-closed at import |
| Admin API | `gateway/admin.py` | Key CRUD, custom providers, usage and stats |
| Router | `routing/router.py` | Provider resolution, key selection, failover, metric emission |
| Key manager | `core/key_manager.py` | Fernet encryption, key selection SQL, rate-limit accounting |
| Providers | `providers/*.py` | A shared adapter for OpenAI-compatible vendors, including custom ones, and a translating one for Anthropic |
| Semantic cache | `cache/redis_client.py` | Embedding generation, cosine similarity lookup, write-back |
| Database | `core/database.py` | aiosqlite singleton, schema, custom providers, per-key usage buckets |
| Config | `core/config.py` | `pydantic-settings` model, instantiated once at import |
| Metrics | `core/metrics.py` | Prometheus counter/histogram/gauge definitions |

`gateway/` and `routing/` have no `__init__.py` — they are namespace packages. `pytest.ini`
sets `pythonpath = .` so a bare `pytest` can import them.

## Package dependency direction

```
gateway/  ──►  routing/  ──►  providers/
   │              │              │
   └──────────────┴──────────────┴──►  core/   (config, schemas, database, key_manager, metrics)
   │
   └──►  cache/
```

`core/` depends on nothing above it. `gateway/auth.py` exists as a separate module purely
to break a cycle: `gateway/main.py` imports `admin_router` from `gateway/admin.py`, so
`admin.py` cannot import its guard from `main.py`.

## Request flow

`gateway/main.py`, `chat_completions`.

1. **Authenticate.** `Depends(require_client)` runs before the handler body. Unauthenticated
   callers never reach any provider quota. See [auth.md](auth.md).
2. **Resolve the provider.** An omitted `provider` becomes the router's default, so that both
   spellings are the same request to the cache.
3. **Cache lookup.** Streams skip this step and step 5. `cache.get_cached_response(request)` returns
   `(response_or_None, highest_similarity)`. On a hit: increment `CACHE_HITS`, set
   `X-Cache: HIT` and `X-Semantic-Similarity`, return immediately — the provider is never
   called. Any exception here is caught and logged as a warning; a broken cache degrades to
   a miss rather than failing the request.
4. **Route.** On a miss, or for a stream, increment `CACHE_MISSES` and call `router.route_request(request)`,
   or `router.stream_request(request)` for a stream.
   See [routing-and-keys.md](routing-and-keys.md).
5. **Write back.** `cache.set_cached_response(...)`, also best-effort — a failure is logged
   and the response is still returned.
6. **Set headers and return.** `X-Cache: MISS`, `X-Provider`, `X-Latency-Ms`, and
   `X-Semantic-Similarity` *only if a comparison actually ran* (`highest_similarity > -1.0`).
   When the cache is disabled or the prompt was empty no similarity was computed, and
   reporting a sentinel value would be a lie.
7. **Errors.** A parameter an adapter cannot translate returns 400, and a 4xx the router
   does not retry returns the provider's own status and message, both in the OpenAI error
   shape. Any other exception escaping the router becomes `HTTPException(502)` with the
   underlying message in `detail`.

```
request ──► auth ──► parse body ────► cache ──HIT──► response (X-Cache: HIT)
                                        │
                                       MISS
                                        ▼
                                     router ──► provider ──► cache write ──► response
                                        │
                                      raises
                                        ▼
                                      502 Bad Gateway
```

## Startup flow

`gateway/main.py`, the `lifespan` context manager.

1. `init_db()` — create the schema if absent, run the lightweight column migration.
2. `key_manager.seed_from_env()` — if `GROQ_API_KEY` is set *and* there are no `groq` rows
   yet, insert it with the label `env-default`. It will not duplicate on restart.
3. Look up the default provider. An unknown `SWITCHBOARD_PROVIDER` is logged as an error, not
   fatal, because it may name a custom provider that is added later.
4. Set the `ACTIVE_KEYS` gauge per provider from the enabled keys in the database.
5. **Redis probe.** `await cache.redis_client.ping()` sets the module global `_cache_status`
   to `"ok"` or `"unavailable"`. This exists because `redis.from_url()` is lazy and opens no
   connection at construction, and without `GOOGLE_API_KEY` the cache read path returns
   before it ever touches Redis — so a wrong `REDIS_PASSWORD` or a dead Redis was previously
   completely invisible. The probe **fails loud, not closed**: it logs an error and the
   gateway keeps serving, because the cache is an optimisation, not a security control.
6. Spawn two background tasks (below).

On shutdown both tasks are cancelled.

## Background tasks

| Task | Interval | Defined at | What it does |
|---|---|---|---|
| `_rate_limit_sweeper` | `SWEEPER_INTERVAL_SECONDS = 5` | `gateway/main.py` | Calls `key_manager.reset_expired_keys()`, which NULLs the remaining-quota columns for enabled keys whose `rate_limit_resets_at` has passed, making them selectable again |
| `_usage_bucket_cleanup` | `USAGE_CLEANUP_INTERVAL_SECONDS = 600` | `gateway/main.py` | Calls `cleanup_old_buckets()`, deleting `key_usage_buckets` rows older than 25 hours |

Both loops swallow non-cancellation exceptions and log a warning, so a transient database
error does not silently kill the task for the lifetime of the process.

## State stores

- **SQLite** (`SQLITE_DB_PATH`) — provider keys (encrypted), custom providers, rate-limit state,
  usage buckets.
  Single-writer; see [data-model.md](data-model.md).
- **Redis** (`REDIS_URL`) — semantic cache entries only, 1-hour TTL. Nothing in Redis is
  authoritative; losing it costs cache hits and nothing else.
- **Process memory** — the parsed token frozensets (`gateway/auth.py`) and `_cache_status`.
  Both are set at startup and only change on restart.
