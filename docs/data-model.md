# Data model

There are two stores. SQLite holds everything that matters. Redis holds only the response cache and
can be lost at any time.

## SQLite

The path is `SQLITE_DB_PATH`. The schema is `SCHEMA_SQL` in `core/database.py`.

| Table | Holds |
|---|---|
| [`api_keys`](#api_keys) | Provider keys, encrypted, with their remaining quota |
| [`provider_config`](#provider_config) | Providers you added |
| [`key_usage_buckets`](#key_usage_buckets) | Requests and tokens per key and minute |
| [`client_keys`](#client_keys) | Client tokens, hashed, with their limits |
| [`model_routes`](#model_routes) | Aliases |
| [`model_prices`](#model_prices) | Prices |
| [`request_log`](#request_log) | One row per request |

**What a backup reveals:** provider keys can be read only with `ENCRYPTION_KEY`, so do not store the
two together. Client tokens cannot be recovered from their hashes. The request log holds no prompts
or replies, but it does show who used which model and when.

### Connection

`get_db()` returns one shared `aiosqlite` connection, which avoids `database is locked` between
concurrent tasks. It is opened on first use and closed at shutdown. Reports under `/admin/analytics`
and `/admin/requests` open a connection of their own, so that a long one does not hold up requests.

| Pragma | Value | Why |
|---|---|---|
| `journal_mode` | `WAL` | Readers do not block the writer |
| `synchronous` | `NORMAL` | Not every commit waits for the disk. A power cut can lose the last moments but cannot damage the file |
| `busy_timeout` | `5000` | Wait up to 5 seconds for a lock |
| `foreign_keys` | `ON` | SQLite's default is off, and deleting a key relies on it |

SQLite has one writer, and several parts of the gateway keep state in memory. Run one gateway
process.

### `api_keys`

| Column | Type | Default | Notes |
|---|---|---|---|
| `id` | INTEGER, primary key | | `key_id` elsewhere, and the metric label `key_label` |
| `provider` | TEXT NOT NULL | | In lowercase |
| `api_key_encrypted` | TEXT NOT NULL | | Encrypted with `ENCRYPTION_KEY`. Never returned by the API |
| `label` | TEXT NOT NULL | `''` | A name for people. `env-default` is the key copied from `GROQ_API_KEY` |
| `is_enabled` | INTEGER NOT NULL | `1` | 0 = never used. Set to 0 when the provider answers 401 |
| `rate_limit_remaining_tokens` | INTEGER | `NULL` | From the provider's last answer. `NULL` = not known, treated as available. 100 or fewer = used up |
| `rate_limit_remaining_requests` | INTEGER | `NULL` | The same for requests. 0 = used up |
| `rate_limit_reset_tokens` | TEXT | `NULL` | Time until the token limit resets, as the provider wrote it, such as `1m6s` |
| `rate_limit_reset_requests` | TEXT | `NULL` | The same for requests |
| `rate_limit_resets_at` | TEXT | `NULL` | When the key can be used again, UTC. Once it has passed, the background sweeper clears this column and both remaining counts |
| `last_used_at` | TEXT | `NULL` | UTC. Written when quota headers arrive or a 429 does, so it stays empty for providers that send no quota |
| `created_at` | TEXT NOT NULL | now | UTC |

The same key can be stored twice. The two rows then track their quota separately. Encryption gives a
different result each time, so the database cannot notice.

### `provider_config`

One row per provider added through `POST /admin/providers`. Groq, Google and Anthropic are in the
code, not here.

| Column | Type | Default | Notes |
|---|---|---|---|
| `id` | INTEGER, primary key | | |
| `provider` | TEXT NOT NULL UNIQUE | | The name, in lowercase |
| `is_enabled` | INTEGER NOT NULL | `1` | Not used |
| `base_url` | TEXT NOT NULL | `''` | |
| `created_at` | TEXT NOT NULL | now | UTC |

Deleting a provider deletes its rows in `api_keys` in the same transaction.

### `key_usage_buckets`

Feeds `GET /admin/keys/usage`.

| Column | Type | Default | Notes |
|---|---|---|---|
| `key_id` | INTEGER NOT NULL | | Refers to `api_keys(id)`. Deleting the key deletes these rows |
| `bucket_minute` | TEXT NOT NULL | | UTC, such as `2026-12-28T10:05` |
| `request_count` | INTEGER NOT NULL | `0` | |
| `total_tokens` | INTEGER NOT NULL | `0` | Prompt and reply |

The primary key is `(key_id, bucket_minute)`. The index `idx_usage_bucket_minute` is on
`bucket_minute`. Rows older than 25 hours are deleted every 10 minutes, so there are at most about
1500 per key.

### `client_keys`

Tokens created through `/admin/clients`. See [auth.md](auth.md#database-client-tokens).

| Column | Type | Default | Notes |
|---|---|---|---|
| `id` | INTEGER, primary key | | |
| `name` | TEXT NOT NULL | | Need not be unique |
| `token_hash` | TEXT NOT NULL UNIQUE | | SHA-256 of the token. Never returned by the API |
| `token_prefix` | TEXT NOT NULL | | The first 8 characters, to recognise a token by |
| `is_enabled` | INTEGER NOT NULL | `1` | |
| `rpm_limit` | INTEGER | `NULL` | `NULL` = no limit, here and in the next two |
| `tpm_limit` | INTEGER | `NULL` | |
| `budget_usd` | REAL | `NULL` | |
| `budget_period` | TEXT NOT NULL | `'month'` | `day` or `month`, UTC |
| `allowed_models` | TEXT NOT NULL | `'[]'` | JSON list. Empty = all models |
| `expires_at` | TEXT | `NULL` | UTC. `NULL` = never |
| `created_at` | TEXT NOT NULL | | UTC |
| `last_used_at` | TEXT | `NULL` | UTC, written at most once a minute |

The money spent is not stored here. It is summed from `request_log`.

### `model_routes`

| Column | Type | Default | Notes |
|---|---|---|---|
| `alias` | TEXT, primary key | | What clients send as `model` |
| `strategy` | TEXT NOT NULL | `'priority'` | `priority` or `weighted` |
| `targets` | TEXT NOT NULL | | JSON list of `{provider, model, weight}`, in order |
| `created_at` | TEXT NOT NULL | | UTC. Stays the same when the alias is changed |

Targets do not refer to `provider_config`. If a provider is deleted, aliases keep the target, and
requests skip it.

### `model_prices`

USD per million tokens. See [observability.md](observability.md#prices).

| Column | Type | Default | Notes |
|---|---|---|---|
| `provider` | TEXT NOT NULL | | |
| `model` | TEXT NOT NULL | | |
| `input_per_mtok` | REAL NOT NULL | | |
| `output_per_mtok` | REAL NOT NULL | | |
| `cached_input_per_mtok` | REAL | `NULL` | Tokens read from the provider's prompt cache. `NULL` = same as input |
| `cache_write_per_mtok` | REAL | `NULL` | Tokens written to it. `NULL` = same as input |

The primary key is `(provider, model)`. The table is filled with list prices once per database.
SQLite's `user_version` records that, so prices you change or delete stay that way.

### `request_log`

One row per `/v1` request that was well-formed and had a valid token. **It never holds prompt or
reply text.** Listing models and counting tokens are not logged.

| Column | Type | Default | Notes |
|---|---|---|---|
| `id` | INTEGER, primary key | | |
| `created_at` | TEXT NOT NULL | | When the request arrived, UTC, such as `2026-01-31T12:00:00.000Z` |
| `request_id` | TEXT NOT NULL | | The `X-Request-ID` of the answer |
| `endpoint` | TEXT NOT NULL | | Such as `/v1/chat/completions` |
| `caller_id` | TEXT NOT NULL | | `key:<id>` for database tokens, `env:<hash>` or `admin:<hash>` for the others |
| `caller_name` | TEXT NOT NULL | | The client's name at that time, or `env-` or `admin-` and 4 characters of the hash |
| `client_key_id` | INTEGER | `NULL` | The row in `client_keys`. Not a foreign key, so the log outlives the client |
| `model` | TEXT NOT NULL | | As the caller asked for it, such as an alias |
| `provider` | TEXT | `NULL` | Who answered, or was tried last. On a cache hit, who answered first |
| `provider_model` | TEXT | `NULL` | The model sent to that provider |
| `key_id` | INTEGER | `NULL` | The row in `api_keys` |
| `status` | TEXT NOT NULL | | `success`, `error`, `cancelled` or `rejected`. See below |
| `http_status` | INTEGER NOT NULL | | 499 if the client left before the answer began |
| `stream` | INTEGER NOT NULL | | 0 or 1 |
| `cache` | TEXT NOT NULL | | `HIT`, `MISS` or `BYPASS` |
| `prompt_tokens` | INTEGER NOT NULL | `0` | All of them, the next two included |
| `cached_tokens` | INTEGER NOT NULL | `0` | Read from the provider's prompt cache |
| `cache_write_tokens` | INTEGER NOT NULL | `0` | Written to the provider's prompt cache |
| `completion_tokens` | INTEGER NOT NULL | `0` | |
| `usage_estimated` | INTEGER NOT NULL | `0` | 1 = the provider did not report all counts, so they were estimated from the text |
| `cost_usd` | REAL | `NULL` | `NULL` = not known. 0 on cache hits |
| `saved_usd` | REAL | `NULL` | Only on cache hits: what the answer would have cost |
| `latency_ms` | REAL NOT NULL | | From arrival to the end of the answer |
| `ttft_ms` | REAL | `NULL` | Streams only: time to the first chunk |
| `attempts` | INTEGER NOT NULL | `0` | Calls made to providers, over all keys and targets |
| `error` | TEXT | `NULL` | At most 500 characters, with anything that looks like a key removed |

| `status` | Meaning |
|---|---|
| `success` | The whole answer was delivered |
| `rejected` | The answer was a 4xx, from the gateway or a provider |
| `error` | The answer was a 5xx, or a stream broke after it had begun. `http_status` is 200 in the second case |
| `cancelled` | The client went away |

The index `idx_request_log_created` serves reports and clean-up. The index `idx_request_log_client`,
on `(client_key_id, created_at, cost_usd)`, serves budgets. Rows older than
`REQUEST_LOG_RETENTION_DAYS` are deleted every 10 minutes.

## Upgrades

There is no migration tool. `init_db()` runs at startup. It creates missing tables and indexes, then
adds the columns in `ADDED_COLUMNS` that an older database lacks.

A new column therefore goes in two places: `SCHEMA_SQL` for new databases and `ADDED_COLUMNS` for
existing ones. `CREATE TABLE IF NOT EXISTS` never changes a table that exists.

## Redis

Only the response cache, with all keys under `switchboard:cache:`. See [caching.md](caching.md).

| Key | Type | Holds |
|---|---|---|
| `switchboard:cache:entry:<hash>` | string | One answer as JSON: `response`, `provider`, `provider_model` |
| `switchboard:cache:index:<hash>` | sorted set | The questions asked in one context, scored by expiry. Each member is an entry's hash and the question's vector |

Both expire after `CACHE_TTL_SECONDS`. An index holds at most 256 questions. The hashes cover the
caller, so one caller never gets another's answers. Entries hold replies as plain text, which is why
Redis has a password and no host port.
