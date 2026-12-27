# Configuration

Configuration comes from three places, in decreasing order of how much you should touch them:

1. **Environment variables** read by `core/config.py` into a Pydantic `Settings` model.
2. **Compose-level variables** that never reach Python — passwords and host port mappings.
3. **Hardcoded constants** in the source. Not configurable today; listed here because they
   determine behaviour you may need to reason about.

For how to *generate* the required secrets and get a stack running, see the
[root README](../README.md). This page is the exhaustive list, not the tutorial.

## The Settings model

`core/config.py` defines `Settings(BaseSettings)` with `env_file = ".env"` and
`extra = "allow"`. The module instantiates a singleton `settings` **at import time**, which
matters: anything that imports `core.config` — directly or transitively — freezes the
configuration as it was at that moment. `tests/conftest.py` sets its environment before any
such import for exactly this reason.

`extra = "allow"` means unrecognised variables in `.env` are accepted rather than rejected.
A typo in a variable name will not raise; it will silently leave the real setting at its
default.

| Variable | Type | Default | Required | Effect |
|---|---|---|---|---|
| `ENCRYPTION_KEY` | `str` | `""` | **Yes** | Fernet key for encrypting provider keys at rest. Empty raises `RuntimeError` on the first key operation, with a generation command in the message |
| `ADMIN_TOKENS` | `str` | `""` | **Yes** | Comma-separated. Guards `/admin/*`, `/openapi.json`, `/metrics`; also valid on `/v1/*`. Empty means the gateway **refuses to start** |
| `CLIENT_TOKENS` | `str` | `""` | **Yes** | Comma-separated. Guards `/v1/*` only. Empty means the gateway **refuses to start** |
| `GROQ_API_KEY` | `str` | `""` | No | Seeded into the database at startup if set and no `groq` keys exist yet |
| `GOOGLE_API_KEY` | `str` | `""` | No | Used for the cache's embeddings only. Unset disables the semantic cache entirely — requests are still served. To send completions to Google, add a key through the admin API |
| `ANTHROPIC_API_KEY` | `str` | `""` | No | **Has no effect on requests.** The router only uses keys stored in the database, and only `GROQ_API_KEY` is seeded into it. Add Anthropic keys through the admin API |
| `SWITCHBOARD_PROVIDER` | `str` | `"groq"` | No | Default provider when a request omits `provider`. `groq`, `google`, `anthropic`, or a custom provider; an unknown name is logged at startup and fails each request that relies on it |
| `REDIS_URL` | `str` | `redis://localhost:6379/0` | No | Compose overrides this to `redis://:${REDIS_PASSWORD}@redis:6379/0` |
| `SQLITE_DB_PATH` | `str` | `data/switchboard.db` | No | Compose sets `/app/data/switchboard.db`, which is the mount point of the named volume. Parent directories are created on first connect |
| `PORT` | `int` | `8000` | No | Only read by the `__main__` block; the container CMD passes `--port 8000` explicitly |
| `HOST` | `str` | `0.0.0.0` | No | Same — only used when running `python -m gateway.main` |

### Which are load-bearing at import

Two settings are validated before any request is served, so a bad value is a startup
failure rather than a runtime surprise:

- `ADMIN_TOKENS` and `CLIENT_TOKENS` — `gateway/auth.py` calls `validate_auth_config()`
  at module import. See [auth.md](auth.md).

An unknown `SWITCHBOARD_PROVIDER` is only logged at startup, because it may name a custom
provider that can be added once the gateway is running.

`ENCRYPTION_KEY` is checked lazily, on the first encrypt or decrypt.
Without it, a gateway with an empty database starts fine and fails on the first
`POST /admin/keys`, unless `GROQ_API_KEY` is set: seeding that key fails the startup.

## Compose-level variables

These are consumed by `docker-compose.yml` and never appear in `Settings`.

| Variable | Default | Service | Notes |
|---|---|---|---|
| `REDIS_PASSWORD` | none | redis, gateway | Uses the `:?` form, so Compose **aborts with a named error** if unset rather than starting a Redis with a missing `--requirepass` argument |
| `GRAFANA_ADMIN_PASSWORD` | none | grafana | Also `:?`. Grafana would silently accept an empty value as "no password set" |
| `GATEWAY_PORT` | `8000` | gateway | Host port mapping |
| `ADMIN_UI_PORT` | `3000` | admin-ui | Host port mapping |
| `PROMETHEUS_PORT` | `9090` | prometheus | Host port mapping |
| `GRAFANA_PORT` | `3001` | grafana | Host port mapping |
| `API_URL` | `http://gateway:8000` | admin-ui | Substituted into the nginx config template |
| `IN_DOCKER` | `true` | gateway | Set by the Dockerfile |
| `GF_SECURITY_ADMIN_USER` | `admin` | grafana | |

Redis has no host port mapping by design — see [deployment.md](deployment.md).

`setup.sh` writes the two passwords and the four ports into `.env`, remapping any host port that is already in use
and persisting the choice so your URLs stay stable across runs.

## Files, not variables

| Path | Written by | Purpose |
|---|---|---|
| `.env` | `setup.sh` | The settings and secrets above. Never committed; excluded from the image by `.dockerignore` |
| `prometheus/scrape_token` | `setup.sh`, mode 600 | The first `ADMIN_TOKENS` entry. Prometheus cannot expand environment variables in its config, so the credential must be a file |
| `VERSION` | manually | Single source of truth for the release number |

If `prometheus/scrape_token` is missing, Docker creates a *directory* at that path and
Prometheus fails to read it. Run `./setup.sh` rather than creating it by hand.

## Hardcoded constants

Not configurable. Change requires a code edit.

| Constant | Value | Defined at | Meaning |
|---|---|---|---|
| `RedisCache.ttl` | `3600` | `cache/redis_client.py` | Cache entry lifetime, seconds |
| `RedisCache.similarity_threshold` | `0.9` | `cache/redis_client.py` | Minimum cosine similarity to count as a hit |
| `RedisCache.embedding_model` | `gemini-embedding-001` | `cache/redis_client.py` | Embedding model |
| `KeyManager.MIN_TOKENS_THRESHOLD` | `100` | `core/key_manager.py` | At or below this remaining-token count a key is treated as exhausted |
| `SWEEPER_INTERVAL_SECONDS` | `5` | `gateway/main.py` | Rate-limit sweeper period |
| `USAGE_CLEANUP_INTERVAL_SECONDS` | `600` | `gateway/main.py` | Usage bucket cleanup period |
| usage bucket retention | 25 hours | `core/database.py` | How long minute buckets are kept |
| `TIMEOUT` | `30.0` seconds, `120.0` for reads | `providers/base.py` | Upstream timeout. The read value is the longest silence allowed, so without streaming it bounds how long a completion may take |
| `DEFAULT_MAX_TOKENS` | `8192` | `providers/anthropic_provider.py` | Used when the caller sets neither `max_tokens` nor `max_completion_tokens`, because the Anthropic API requires one |
| duration parse fallback | `60.0` seconds | `core/key_manager.py` | Used when a reset-duration header cannot be parsed |
