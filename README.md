# SwitchBoard

[![CI](https://github.com/sankalp-happy/switchboard/actions/workflows/ci.yml/badge.svg)](https://github.com/sankalp-happy/switchboard/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)

**A self-hosted gateway between your applications and LLM providers.**

Your applications talk to one address, with one token each. SwitchBoard holds the provider keys,
chooses a key and a provider for every request, moves on to the next one when a call fails, and
records what each request cost.

- **One endpoint, three API formats.** OpenAI chat completions, OpenAI Responses and Anthropic
  Messages. Clients of any of them can use any provider.
- **Your choice of provider.** Groq, Google and Anthropic are built in. Any other service with an
  OpenAI-compatible API can be added by name and URL, while the gateway runs.
- **Key rotation and failover.** Store several keys per provider. The key with the most quota left
  goes first. A model alias can list several providers to try in order, or by weight.
- **Client tokens with limits.** Give each application its own token, with requests and tokens per
  minute, a daily or monthly budget, a list of allowed models and an expiry date.
- **Response cache.** Repeated questions are answered from Redis, separately for each caller.
  With a Google key, questions that mean the same also match.
- **Costs and monitoring.** A log of every request without its text, spend per model and client, a
  web dashboard, Prometheus metrics, a Grafana dashboard and webhook alerts.

Version 0.2.0 is the latest release. This page describes the current code; the
[changelog](CHANGELOG.md) lists what is not released yet. See also [Limitations](#limitations).

---

## Try it in one command

You need Python 3.11 or newer. Docker, Redis and provider keys are not needed.

```bash
git clone https://github.com/sankalp-happy/switchboard.git
cd switchboard
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/demo.py
```

The last command starts the gateway, the dashboard and a pretend provider, and keeps sending
requests. It prints a link and an admin token to log in with. The database is temporary and your
`.env` is not used.

---

## Deploy it

You need Docker with Docker Compose v2.

```bash
./setup.sh
```

The script generates all secrets, asks for provider keys (optional), writes `.env`, starts the
containers and waits until the gateway is healthy. Then it prints the addresses and tokens. You can
run it again at any time: it keeps the values already in `.env`.

| Service     | Default address         | Log in with |
| ----------- | ----------------------- | ----------- |
| Gateway     | <http://localhost:8000> | A client token |
| Dashboard   | <http://localhost:3000> | An entry of `ADMIN_TOKENS` |
| Prometheus  | <http://localhost:9090> | Nothing |
| Grafana     | <http://localhost:3001> | User `admin`, password `GRAFANA_ADMIN_PASSWORD` |

If a port is taken, the script chooses another one, saves it in `.env` and prints it. If the start
fails, it writes the logs to `setup-failure-<timestamp>.log` and removes the containers it started.

| Flag                | Effect |
| ------------------- | ------ |
| `--minimal`         | Gateway, Redis and dashboard only, without Prometheus and Grafana |
| `--yes`             | Ask nothing. Takes values from the environment or `.env` |
| `--rebuild`         | Build the images without Docker's cache |
| `--dry-run`         | Run the checks and write `.env`, but start nothing |
| `--keep-on-failure` | Leave the containers running after a failure |
| `--no-color`        | Plain output |
| `--help`            | Show all options |

Check that it runs:

```bash
curl http://localhost:8000/health
# {"status":"ok","version":"0.2.0","cache":"ok"}
```

`/health` always answers 200 while the process runs. `cache` is `unavailable` when Redis does not
answer; requests are then served without the cache. `/ready` answers 503 when the database does not
work. Neither needs a token.

The gateway speaks plain HTTP. Put a reverse proxy with TLS in front of it before you use it over a
network. [docs/deployment.md](docs/deployment.md) describes the containers, and
[SECURITY.md](SECURITY.md) how to run them safely.

**Upgrading?** Read the behaviour changes in the [changelog](CHANGELOG.md), then run `./setup.sh`
again. The database is updated at startup.

<details>
<summary>Manual setup, without the script</summary>

Create `.env` and generate the five required secrets:

```bash
cp .env.example .env
for name in ENCRYPTION_KEY ADMIN_TOKENS CLIENT_TOKENS REDIS_PASSWORD GRAFANA_ADMIN_PASSWORD; do
  sed -i.bak "s|^$name=\$|$name=$(openssl rand -base64 32 | tr '+/' '-_')|" .env && rm .env.bak
done
```

Prometheus reads its admin token from a file, which must exist before the first start:

```bash
sed -n 's/^ADMIN_TOKENS=//p' .env | tr -d '\n' > prometheus/scrape_token
docker compose up --build
```

</details>

---

## Set it up

Everything here can be done in the dashboard. The commands do the same with the
[admin API](#admin-api).

```bash
GATEWAY=http://localhost:8000
ADMIN_TOKEN="one-entry-of-ADMIN_TOKENS"
```

**1. Add a provider key.** Repeat this for more keys or providers.

```bash
curl $GATEWAY/admin/keys \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"provider": "anthropic", "api_key": "sk-ant-...", "label": "team key"}'
```

Of the keys in `.env`, only `GROQ_API_KEY` is copied into the gateway's key store. Add Google and
Anthropic keys as shown, even if you gave them to `setup.sh`.

To use another service, such as OpenAI, Mistral, or Ollama on your own machine, first add it as a
provider. `base_url` is the one you would give an OpenAI client. A server that needs no key still
needs a placeholder, such as `none`.

```bash
curl $GATEWAY/admin/providers \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "mistral", "base_url": "https://api.mistral.ai/v1"}'
```

In Docker, `localhost` is the gateway's own container. See [docs/providers.md](docs/providers.md).

**2. Create a model alias** (optional). Clients send `smart` as the model. The gateway tries the
targets in order.

```bash
curl -X PUT $GATEWAY/admin/routes/smart \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"targets": [{"provider": "anthropic", "model": "claude-sonnet-5-6"},
                   {"provider": "google", "model": "gemini-4-neon"}]}'
```

With `"strategy": "weighted"`, each target's `weight` decides how often it goes first.

**3. Create a client token** for each application. Every limit is optional.

```bash
curl $GATEWAY/admin/clients \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "my-app", "rpm_limit": 60, "budget_usd": 20, "budget_period": "month"}'
```

The answer contains the token, which starts with `sb-`. It is shown only this once, because the
gateway stores a hash of it. A token with a budget can only use models that have a price; add
missing ones under Prices. The entries of `CLIENT_TOKENS` in `.env` also work, without any limits.

---

## Connect a client

`model` can be:

- an alias, such as `smart`;
- `provider/model`, such as `groq/openai/gpt-oss-20b`;
- a plain model name, which goes to the default provider (`SWITCHBOARD_PROVIDER`), or to the one
  named in the extra body field `provider`.

`GET /v1/models` lists the aliases and models a token may use.

**curl**

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $CLIENT_TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "smart", "messages": [{"role": "user", "content": "What is the capital of France?"}]}'
```

**OpenAI SDK**, for chat completions, responses and embeddings:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="your-client-token")

answer = client.chat.completions.create(
    model="smart",
    messages=[{"role": "user", "content": "Explain quantum computing in one sentence."}],
)
print(answer.choices[0].message.content)

print(client.responses.create(model="smart", input="Name three rivers.").output_text)
```

**Anthropic SDK.** The base URL has no `/v1`:

```python
from anthropic import Anthropic

client = Anthropic(base_url="http://localhost:8000", api_key="your-client-token")

message = client.messages.create(
    model="smart",
    max_tokens=500,
    messages=[{"role": "user", "content": "Explain quantum computing in one sentence."}],
)
print(message.content[0].text)
```

**Claude Code**

```bash
export ANTHROPIC_BASE_URL=http://localhost:8000
export ANTHROPIC_AUTH_TOKEN=your-client-token
export ANTHROPIC_MODEL=smart
export ANTHROPIC_DEFAULT_HAIKU_MODEL=smart   # its background tasks use this one
claude
```

Requests that go to Anthropic are passed on unchanged, so thinking and prompt caching keep working.
Other providers get a translation. Claude Code has completed a tool loop through the gateway, but
only against a pretend provider so far.

### Endpoints

| Endpoint | Purpose |
| -------- | ------- |
| `POST /v1/chat/completions` | OpenAI chat completions, with streaming, tools and images |
| `POST /v1/responses` | OpenAI Responses. Nothing is stored, so send the whole conversation each time |
| `POST /v1/messages` | Anthropic Messages. Also accepts the token as `x-api-key` |
| `POST /v1/messages/count_tokens` | Anthropic's own count for its models, an estimate for others |
| `POST /v1/embeddings` | Needs a concrete model, not an alias. Not available for Anthropic |
| `GET /v1/models`, `GET /v1/models/{id}` | Aliases and the models of every provider that has a key |

Responses carry headers that say what happened:

| Header | Meaning |
| ------ | ------- |
| `X-Cache` | `HIT`, `MISS`, or `BYPASS` if the cache was not asked |
| `X-Cache-Type` | On a hit: `exact` or `semantic` |
| `X-Semantic-Similarity` | How alike the closest cached question is, up to 1 |
| `X-Provider` | The provider that answered. Not on cache hits |
| `X-Latency-Ms` | How long the provider took. Not on streams or cache hits |
| `X-Request-ID` | Finds the request in the dashboard. You can send your own |

[docs/api-reference.md](docs/api-reference.md) has every route, field and error.

---

## How a request is handled

```
client ──► token ──► limits and budget ──► cache ──► router ──► provider
                                             │         │  next key or next target on failure
                                             ▼         ▼
                                           answer ──► request log, cost, metrics
```

- **Failover.** A 429, a refused key (401), a 5xx or a lost connection moves on to the next key,
  then to the alias's next target. A 400 or 422 goes straight back to the client. If every key is
  rate limited, the client gets 429 with the shortest `Retry-After`. Once a streamed answer has
  started, it cannot move.
- **Circuit breaker.** After 5 failures in a row a provider is tried last for 30 seconds, as long
  as the alias has another target.
- **Cache.** Only finished text answers are stored, for one hour by default. Requests with tools or
  images skip the cache, and so do `/v1/messages` requests that Anthropic may answer. A client can
  skip it with `Cache-Control: no-cache` (do not read) or `no-store` (do not read or write).
- **Limits.** Over a limit, the client gets 429 with `Retry-After`. Over its budget, it gets 429
  with the code `insufficient_quota`.

Details: [architecture](docs/architecture.md), [routing and keys](docs/routing-and-keys.md),
[caching](docs/caching.md), [tokens and limits](docs/auth.md).

The gateway is written in Python with FastAPI. It keeps its data in SQLite, with provider keys
encrypted, and its cache in Redis 7. The dashboard is static HTML and JavaScript served by nginx.

To see what the gateway adds to a request on your machine, run `python scripts/benchmark.py`.

---

## Admin API

These routes need an admin token. Client tokens cannot use them.

| Method   | Endpoint                  | Description |
| -------- | ------------------------- | ----------- |
| `POST`   | `/admin/keys`             | Add a provider key |
| `GET`    | `/admin/keys`             | List provider keys, masked |
| `PATCH`  | `/admin/keys/{key_id}`    | Enable or disable a key |
| `DELETE` | `/admin/keys/{key_id}`    | Delete a key |
| `GET`    | `/admin/keys/usage`       | Usage per key, last 24 hours and last minute |
| `GET`    | `/admin/stats`            | Key totals and rate-limit status |
| `GET`    | `/admin/providers`        | List providers with their key counts |
| `POST`   | `/admin/providers`        | Add an OpenAI-compatible provider |
| `DELETE` | `/admin/providers/{name}` | Delete an added provider and its keys |
| `GET`    | `/admin/clients`          | List client tokens with limits and spend |
| `POST`   | `/admin/clients`          | Create a client token. The only time it is shown |
| `PATCH`  | `/admin/clients/{client_id}` | Change limits, or disable the token |
| `DELETE` | `/admin/clients/{client_id}` | Revoke a token |
| `GET`    | `/admin/routes`           | List model aliases |
| `PUT`    | `/admin/routes/{alias}`   | Create or replace an alias |
| `DELETE` | `/admin/routes/{alias}`   | Delete an alias |
| `GET`    | `/admin/health`           | Circuit breaker state of each provider |
| `GET`    | `/admin/cache`            | Cache status and number of answers |
| `DELETE` | `/admin/cache`            | Empty the cache |
| `GET`    | `/admin/analytics`        | Totals, time series, and top models, providers and clients |
| `GET`    | `/admin/requests`         | The request log, newest first |
| `GET`    | `/admin/prices`           | List prices per million tokens |
| `PUT`    | `/admin/prices`           | Add or change a price |
| `DELETE` | `/admin/prices`           | Delete a price |
| `POST`   | `/admin/alerts/test`      | Send a test message to the alert webhook |

Interactive API docs are at `/docs`. The page asks for an admin token, because the schema behind it
(`/openapi.json`) lists every admin route, and keeps it in the browser's `localStorage`.

---

## Monitoring

**Dashboard.** Overview, Requests, Clients, Routes, Provider keys, Prices and Playground.

**Costs** are calculated from a price table that starts with list prices for some models. A model
without a price has an unknown cost, never a cost of zero. Check the prices against your providers'
and change them under Prices.

**Alerts.** Set `ALERT_WEBHOOK_URL` to a Slack-style incoming webhook. It gets a message when a
provider refuses a key, has no usable key left, goes down or recovers, and when a client has used
80% or 100% of its budget.

**Metrics.** `/metrics` needs an admin token. `setup.sh` gives Prometheus one, and Grafana starts
with a dashboard for these:

| Metric                                    | Type      | Description |
| ----------------------------------------- | --------- | ----------- |
| `switchboard_requests_total`              | Counter   | Requests to `/v1` by endpoint, outcome and cache result |
| `switchboard_cost_usd_total`              | Counter   | Estimated spend by provider and model |
| `switchboard_time_to_first_token_seconds` | Histogram | Time until a streamed answer starts |
| `switchboard_provider_requests_total`     | Counter   | Calls to providers by key and status |
| `switchboard_provider_latency_seconds`    | Histogram | Provider response time |
| `switchboard_tokens_processed_total`      | Counter   | Tokens by provider, key and direction |
| `switchboard_key_switches_total`          | Counter   | Times a request moved on to another key |
| `switchboard_fallbacks_total`             | Counter   | Times a request moved on to another target |
| `switchboard_breaker_open`                | Gauge     | 1 while a provider's circuit breaker is open |
| `switchboard_active_keys`                 | Gauge     | Enabled keys per provider |
| `switchboard_cache_hits_total`            | Counter   | Answers from the cache |
| `switchboard_cache_misses_total`          | Counter   | Cache lookups that found nothing |

More in [docs/observability.md](docs/observability.md).

---

## Settings

Settings are environment variables, or lines in `.env`. A value out of range stops the start, and
an unknown name in `.env` causes a warning. [docs/configuration.md](docs/configuration.md) explains
each one.

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `ENCRYPTION_KEY` | required | Encrypts the provider keys in the database |
| `ADMIN_TOKENS` | required | Comma-separated. For `/admin/*`, `/metrics` and `/openapi.json`; also valid on `/v1/*` |
| `CLIENT_TOKENS` | required | Comma-separated. For `/v1/*` only, without limits |
| `REDIS_PASSWORD` | required by Compose | Password of the Redis container |
| `GRAFANA_ADMIN_PASSWORD` | required by Compose | Password of Grafana's `admin` user |
| `GROQ_API_KEY` | empty | Copied into the key store at startup if it has no Groq key |
| `GOOGLE_API_KEY` | empty | Turns on semantic matching in the cache. Used for embeddings only |
| `ANTHROPIC_API_KEY` | empty | Has no effect on requests. Add the key in the dashboard |
| `SWITCHBOARD_PROVIDER` | `groq` | The provider for plain model names |
| `CACHE_TTL_SECONDS` | `3600` | How long answers are kept. `0` turns the cache off |
| `CACHE_SIMILARITY_THRESHOLD` | `0.9` | How alike two questions must be to share an answer, 0 to 1 |
| `BREAKER_FAILURES` | `5` | Failures in a row that open a provider's circuit breaker |
| `BREAKER_COOLDOWN_SECONDS` | `30` | How long it stays open |
| `REQUEST_LOG_RETENTION_DAYS` | `90` | Days to keep the request log, at least 31 |
| `ALERT_WEBHOOK_URL` | empty | Where alerts are posted. Empty turns them off |
| `LOG_FORMAT` | `text` | `json` writes one JSON object per line |
| `REDIS_URL` | `redis://localhost:6379/0` | Compose sets its own |
| `SQLITE_DB_PATH` | `data/switchboard.db` | The database file. Compose sets its own |
| `PORT` | `8000` | Only for `python -m gateway.main` |
| `HOST` | `0.0.0.0` | Only for `python -m gateway.main` |

The ports that Compose publishes on your machine:

| Variable | Default | Service |
| -------- | ------- | ------- |
| `GATEWAY_PORT` | `8000` | Gateway |
| `ADMIN_UI_PORT` | `3000` | Dashboard |
| `PROMETHEUS_PORT` | `9090` | Prometheus |
| `GRAFANA_PORT` | `3001` | Grafana |

---

## Data handling

- **Completions** go only to the provider that serves them.
- **Google sees questions if `GOOGLE_API_KEY` is set**, whichever provider answers. The last
  message of a request is sent to Google's `gemini-embedding-001` when the cache has no exact match.
  Requests that skip the cache are not sent. Leave the setting empty to avoid this.
- **Redis holds answers** for `CACHE_TTL_SECONDS`, unencrypted, even without a Google key. Questions
  are stored as hashes and vectors, not as text. Compose does not publish Redis to the host and
  protects it with a password. `CACHE_TTL_SECONDS=0` turns the cache off.
- **The request log holds no prompts or answers.** It has the client, model, token counts, cost,
  timing and error message, with anything that looks like a key removed.
- **Provider keys** are encrypted in SQLite with `ENCRYPTION_KEY`. Client tokens are stored as hashes.
- **Alerts**, if turned on, send client and provider names to your webhook.

---

## Limitations

The larger ones are tracked in [docs/TODOS.md](docs/TODOS.md).

- **One process.** SQLite has one writer. Rate limits and circuit breakers are kept in memory: they
  start from zero after a restart, and two gateways would not share them.
- **Budgets are not exact.** Running requests hold back an estimate of at most 1000 reply tokens, so
  long replies can go over a budget. Prices with several tiers are simplified to one.
- **A stream cannot switch providers once it has started.** If the provider fails then, the stream
  ends with an `error` event and the client has to retry.
- **Translation loses what has no counterpart.** For Claude behind the OpenAI formats, a parameter
  such as `seed` is refused with 400 and thinking is not returned. For other providers behind
  `/v1/messages`, thinking is dropped and Anthropic's own server tools are refused. `/v1/responses`
  has no stored conversations and no hosted tools.
- **Tested against simulated providers.** The automated tests do not call real ones, because that
  needs paid keys.
- **The similarity threshold is a starting point.** The default of 0.9 has not been checked again
  since the way questions are compared changed. Raise it, or leave `GOOGLE_API_KEY` empty, if a
  wrong match would do harm.

---

## Development

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

The tests need no keys. The few that need `redis-server` are skipped if it is not installed. To run
the gateway without Docker:

```bash
export ENCRYPTION_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
export ADMIN_TOKENS="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export CLIENT_TOKENS="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
echo "admin: $ADMIN_TOKENS"
uvicorn gateway.main:app --port 8000 --reload
```

Keep the same `ENCRYPTION_KEY`, or stored provider keys can no longer be read. Redis is optional
here: the gateway serves requests without it, but does not cache.

| Test file | What it covers |
| --------- | -------------- |
| `tests/test_abuse.py` | What a hostile or careless caller must not be able to do |
| `tests/test_admin_api.py` | Admin API for keys and providers |
| `tests/test_alerts.py` | Webhook alerts |
| `tests/test_analytics.py` | Request log, prices and reports |
| `tests/test_auth.py` | Tokens and the two scopes |
| `tests/test_cache.py` | The cache over HTTP and with a real Redis |
| `tests/test_chat_parameters.py` | Tools, content parts, parameters, Anthropic translation |
| `tests/test_clients.py` | Client tokens and their limits |
| `tests/test_config.py` | Validation of settings |
| `tests/test_custom_providers.py` | Adding, using and deleting providers |
| `tests/test_dashboard.py` | Simple mistakes in the dashboard's files |
| `tests/test_docs.py` | That the docs match the code |
| `tests/test_key_manager.py` | Key encryption, order and quotas |
| `tests/test_messages.py` | `/v1/messages` translated for other providers |
| `tests/test_models.py` | Model list and embeddings |
| `tests/test_native_messages.py` | `/v1/messages` passed through to Anthropic |
| `tests/test_ops.py` | Startup, readiness, logs, container entrypoint |
| `tests/test_provider_routing.py` | Choosing the provider of a request |
| `tests/test_responses.py` | `/v1/responses` |
| `tests/test_routes.py` | Aliases, fallback and circuit breakers |
| `tests/test_routing.py` | Failover between keys |
| `tests/test_semantic_cache.py` | What the cache may and may not match |
| `tests/test_streaming.py` | Streams, failures part-way, disconnects |
| `tests/test_token_exhaustion.py` | The key-rotation load generator |
| `tests/test_usage_tracking.py` | Usage per key |

## Project Structure

```
switchboard/
├── gateway/                     # The HTTP API
│   ├── main.py                  # App, startup, /health, /ready, /metrics
│   ├── completions.py           # The path of every chat request, /v1/chat/completions
│   ├── responses.py             # /v1/responses
│   ├── messages.py              # /v1/messages and count_tokens
│   ├── models.py                # /v1/models and /v1/embeddings
│   ├── auth.py                  # Admin and client tokens
│   ├── limits.py                # Rate limits, budgets, allowed models
│   ├── errors.py                # Errors in OpenAI's shape
│   ├── admin.py                 # Admin API: keys and providers
│   ├── admin_clients.py         # Admin API: client tokens
│   ├── admin_routing.py         # Admin API: aliases and provider health
│   ├── admin_cache.py           # Admin API: cache
│   └── admin_analytics.py       # Admin API: reports, request log, prices
├── core/                        # Storage and shared parts
│   ├── config.py                # Settings
│   ├── database.py              # SQLite schema and connection
│   ├── key_manager.py           # Provider keys: encryption, quotas, order
│   ├── client_keys.py           # Client tokens
│   ├── routes.py                # Model aliases
│   ├── request_log.py           # One row per request, redaction
│   ├── pricing.py               # Prices and costs
│   ├── alerts.py                # Webhook alerts
│   ├── metrics.py               # Prometheus metrics
│   ├── http.py                  # Shared HTTP client
│   ├── log_format.py            # Text or JSON logs
│   └── schemas.py               # Request and response models
├── routing/
│   ├── router.py                # Chooses keys and targets, fails over
│   └── breaker.py               # Circuit breakers
├── providers/                   # One adapter per kind of provider API
│   ├── base.py
│   ├── openai_compat.py         # Any OpenAI-compatible service
│   ├── groq_provider.py
│   ├── google_provider.py
│   └── anthropic_provider.py    # Translated and native requests
├── cache/
│   └── redis_client.py          # Response cache
├── vis/                         # Dashboard: static files and nginx
├── site/                        # Project website
├── scripts/                     # Demo, mock provider, benchmark, checks
├── prometheus/                  # Scrape configuration
├── grafana/                     # Dashboard and its provisioning
├── tests/
├── docs/                        # Reference documentation
├── setup.sh                     # One-command install
├── docker-compose.yml
├── docker-entrypoint.sh         # Drops root before the server starts
├── Dockerfile
├── .env.example                 # Every setting, with comments
├── requirements.txt             # Runtime dependencies
├── requirements-dev.txt         # Runtime and test dependencies
├── VERSION                      # The release number
└── CHANGELOG.md
```

---

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) explains the setup, the tests and what a pull request needs.

- [Report a bug or request a feature](https://github.com/sankalp-happy/switchboard/issues/new/choose)
- [Report a security vulnerability privately](SECURITY.md)
- [Known gaps to work on](docs/TODOS.md)
- [Code of Conduct](CODE_OF_CONDUCT.md)

## License

[MIT](LICENSE) © 2026 Sankalp Shankar and the SwitchBoard contributors. Contributions are accepted
under the same license; see [CONTRIBUTING.md](CONTRIBUTING.md#licensing-of-contributions).

Grafana, which Compose runs as a separate container, is licensed AGPLv3 by Grafana Labs. It is
neither linked nor vendored, so it does not affect the license of this project.
