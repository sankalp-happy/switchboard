# Configuration

There are three places:

1. **Settings** of the gateway: environment variables or `.env`, read by `core/config.py`.
2. **Compose variables**: passwords and host ports, used only by `docker-compose.yml`.
3. **Constants** in the source. They are listed here because they explain behaviour you may see.

Providers, keys, client tokens, routes and prices are not settings. They live in the database and
are changed through the dashboard or the [admin API](api-reference.md#admin-api) while the gateway
runs. For a first setup, see the [root README](../README.md).

## Settings

They are read once, at startup. After a change, restart the gateway. With Compose, use
`docker compose up -d`, because `docker compose restart` keeps the old environment. A real
environment variable wins over the same name in `.env`.

| Variable | Default | Valid values | Effect |
|---|---|---|---|
| `ENCRYPTION_KEY` | empty | A Fernet key | **Required.** Encrypts provider keys in the database. If you lose or change it, stored keys cannot be read |
| `ADMIN_TOKENS` | empty | Comma-separated list | **Required.** Tokens for `/admin/*`, `/metrics` and `/openapi.json`. They work on `/v1/*` too |
| `CLIENT_TOKENS` | empty | Comma-separated list | **Required.** Tokens for `/v1/*`, without limits. For tokens with limits, see [auth.md](auth.md) |
| `GROQ_API_KEY` | empty | Any | Copied into the database at startup if it holds no Groq key yet |
| `GOOGLE_API_KEY` | empty | Any | Used only for the embeddings of the semantic cache. If empty, only identical requests hit the cache. To send completions to Google, add a key through the dashboard as well |
| `ANTHROPIC_API_KEY` | empty | Any | **Has no effect.** Add Anthropic keys through the dashboard |
| `SWITCHBOARD_PROVIDER` | `groq` | `groq`, `google`, `anthropic` or an added provider | Used when a request names no provider and no alias |
| `REDIS_URL` | `redis://localhost:6379/0` | A Redis URL | Where the cache lives. Compose sets its own value |
| `SQLITE_DB_PATH` | `data/switchboard.db` | A path | The database file. Missing folders are created. Compose sets `/app/data/switchboard.db`, on a volume |
| `CACHE_TTL_SECONDS` | `3600` | Integer, 0 or more | How long an answer stays in the cache. 0 turns the cache off |
| `CACHE_SIMILARITY_THRESHOLD` | `0.9` | 0 to 1 | How alike two questions must be to share an answer. See [caching.md](caching.md) |
| `BREAKER_FAILURES` | `5` | Integer, 1 or more | Failures in a row that open a provider's circuit breaker |
| `BREAKER_COOLDOWN_SECONDS` | `30` | Number, 0 or more | How long an open breaker keeps a provider at the end of the line |
| `REQUEST_LOG_RETENTION_DAYS` | `90` | Integer, 31 or more | Age at which request log rows are deleted. Monthly budgets are summed from the log, hence the minimum |
| `LOG_FORMAT` | `text` | `text` or `json` | `json` writes one object per line |
| `ALERT_WEBHOOK_URL` | empty | An `http` or `https` URL | Where [alerts](observability.md#alerts) are posted. Empty = off. Keep it secret: anyone who has the URL can post to it |
| `PORT` | `8000` | 0 to 65535 | Only for `python -m gateway.main`. The container sets its own |
| `HOST` | `0.0.0.0` | An address | Same |

### When a value is wrong

| Problem | What happens |
|---|---|
| A value outside the valid range | The gateway does not start. The error names the setting and never shows the value |
| `ADMIN_TOKENS` or `CLIENT_TOKENS` is empty | The gateway does not start |
| `ENCRYPTION_KEY` is missing or not a Fernet key | An error in the log at startup. Adding a key answers 500, and stored keys are unusable. If `GROQ_API_KEY` is set and has to be copied, the gateway does not start |
| `SWITCHBOARD_PROVIDER` is unknown | An error in the log at startup, because the provider can still be added. Until then, requests that rely on it get 400 |
| An unknown name in `.env`, such as a typo | A warning in the log, with the closest real name. Never the value. Names that start with `COMPOSE_` or `DOCKER_` are ignored. Unknown names in the real environment are not reported |

`core/config.py` creates the `settings` object when it is imported. Anything that imports it freezes
the configuration at that moment. This is why `tests/conftest.py` sets its variables first.

## Compose variables

Used by `docker-compose.yml`, never by the gateway.

| Variable | Default | Service | Notes |
|---|---|---|---|
| `REDIS_PASSWORD` | none | redis, gateway | Compose stops with an error if it is not set |
| `GRAFANA_ADMIN_PASSWORD` | none | grafana | The same. The user is `admin` |
| `GATEWAY_PORT` | `8000` | gateway | Host port |
| `ADMIN_UI_PORT` | `3000` | admin-ui | Host port |
| `PROMETHEUS_PORT` | `9090` | prometheus | Host port |
| `GRAFANA_PORT` | `3001` | grafana | Host port |

`docker-compose.yml` also sets `API_URL=http://gateway:8000` for the dashboard's nginx. Redis has no
host port on purpose, see [deployment.md](deployment.md).

Compose passes on only the variables that `docker-compose.yml` names. A new setting must be added
there as well.

`setup.sh` writes the secrets and the four ports into `.env`. If a port is in use it picks another
one and saves it, so your URLs stay the same on later runs.

## Files

| Path | Written by | Purpose |
|---|---|---|
| `.env` | `setup.sh` | The settings above. Never committed, and not copied into the image |
| `prometheus/scrape_token` | `setup.sh`, mode 600 | The first `ADMIN_TOKENS` entry. Prometheus cannot read environment variables in its config |
| `VERSION` | by hand | The release number |

If `prometheus/scrape_token` is missing, Docker creates a folder with that name and Prometheus cannot
read it. Run `./setup.sh` instead of creating the file by hand.

## Constants

Changing one needs a code edit.

| Constant | Value | Defined in | Meaning |
|---|---|---|---|
| `MAX_BODY_BYTES` | 32 MB | `gateway/main.py` | Larger request bodies get 413 |
| `SWEEPER_INTERVAL_SECONDS` | 5 | `gateway/main.py` | How often keys whose limit has reset are made available again |
| `USAGE_CLEANUP_INTERVAL_SECONDS` | 600 | `gateway/main.py` | How often old minute counts and old request log rows are deleted |
| `TIMEOUT` | 30 s, 120 s for reads | `core/http.py` | Timeout of provider calls. 120 s is the longest silence allowed, so it limits a whole answer only without streaming |
| `DEFAULT_MAX_TOKENS` | 8192 | `providers/anthropic_provider.py` | Reply limit for Anthropic when a chat completion sets none |
| `KeyManager.MIN_TOKENS_THRESHOLD` | 100 | `core/key_manager.py` | A key with this many tokens left, or fewer, counts as used up |
| `WINDOW_SECONDS` | 60 | `gateway/limits.py` | Window of `rpm_limit` and `tpm_limit` |
| `REPLY_ESTIMATE` | 1000 | `gateway/limits.py` | Most reply tokens held for a running request |
| `EMBEDDING_MODEL` | `gemini-embedding-001` | `cache/redis_client.py` | Model of the semantic cache, with 768 dimensions |
| `EMBEDDING_TIMEOUT_SECONDS` | 5 | `cache/redis_client.py` | Longest wait for an embedding. After a timeout, embeddings are skipped for 30 s |
| `MAX_INDEX_ENTRIES` | 256 | `cache/redis_client.py` | Questions compared per context |
| `REDIS_RETRY_SECONDS` | 5 | `cache/redis_client.py` | Pause after Redis could not be reached |
| `LIST_TTL` | 600 s | `gateway/models.py` | How long a provider's model list is kept |
| `REPEAT_SECONDS` | 3600 | `core/alerts.py` | The same alert is sent at most this often |
| minute count retention | 25 hours | `cleanup_old_buckets` in `core/database.py` | Age at which per-key minute counts are deleted |
