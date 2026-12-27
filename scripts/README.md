# scripts/

Tools to try, measure and check SwitchBoard. None of them is part of the gateway or of its
Docker image (see `.dockerignore`). Run them from the root of the repository.

| Script | Use it to | Needs |
|---|---|---|
| `demo.py` | See the gateway and dashboard with live traffic | Python packages only |
| `mock_provider.py` | Stand in for a provider while you develop or test | Python packages only |
| `benchmark.py` | Measure what the gateway adds to a request | Python packages only |
| `verify-hardening.sh` | Check a running Compose stack | A stack started by `setup.sh` |
| `test-container.sh` | Check that the image runs without root | Docker |
| `token_exhaustion.py` | Watch key rotation with real providers. **Costs quota** | A gateway with provider keys |

---

## `demo.py`

Starts the real gateway and dashboard with `mock_provider.py` behind them, creates an alias, a
price and two client tokens, and keeps sending requests. It prints the dashboard's address and an
admin token. The database is temporary and `.env` is not used. Stop it with Ctrl+C.

```bash
python scripts/demo.py
REDIS_URL=redis://localhost:6379/0 python scripts/demo.py    # with the cache
```

`--port` (default 8080) and `--mock-port` (default 9000) change the ports.

---

## `mock_provider.py`

A pretend OpenAI-compatible provider that repeats the last user message, calls the first tool it is
offered, streams, and serves a model list and embeddings. The comment at the top of the file shows
how to add it to a gateway.

```bash
python scripts/mock_provider.py --latency-ms 300 --error-rate 0.1 --rate-limit-rate 0.2
```

| Flag | Default | |
|---|---|---|
| `--host`, `--port` | `127.0.0.1`, `9000` | Where it listens |
| `--latency-ms` | `0` | Wait before each answer |
| `--chunk-delay-ms` | `20` | Wait between the chunks of a stream |
| `--error-rate` | `0` | Share of requests answered with 500, 0 to 1 |
| `--rate-limit-rate` | `0` | Share of requests answered with 429, 0 to 1 |

---

## `benchmark.py`

Sends the same requests to a mock provider directly and through a gateway, and prints the
difference. It starts both itself, with a temporary database. Nothing leaves your machine.

```bash
python scripts/benchmark.py
python scripts/benchmark.py --requests 1000 --concurrency 1 20 100
```

`--redis-url` turns the cache on. The programs share your machine's processor, so compare only runs
on the same machine. CI runs it to see that it works and ignores the numbers.

---

## `test-container.sh`

Starts the gateway image on a new volume, on a volume that belongs to root as in older versions, and
with `docker run --user`. Each time it checks that the server is user 10001 and can write its
database. CI runs it on every pull request.

```bash
docker build -t switchboard . && ./scripts/test-container.sh switchboard
```

---

## `verify-hardening.sh`

Asserts the deployment hardening is still in place on a running stack: that Redis
is not reachable from the host, that the admin API, completions, `/openapi.json`
and `/metrics` refuse anonymous callers, that a client token cannot reach
`/admin`, that no CORS headers are sent, that the repo is not bind-mounted into
the gateway container, that the gateway does not run as root, and that Grafana
requires a login.

```bash
./scripts/verify-hardening.sh
```

Reads the tokens and ports from the environment, or from `.env`. Run it from the
repo root, after any change to `docker-compose.yml`, `vis/default.conf.template`,
or the auth layer.

---

## `token_exhaustion.py`

A load generator that drives **your own** gateway hard enough to exhaust a
provider key's rate limit, so you can watch automatic key rotation happen.

### Why it exists

`routing/router.py` fails over to the next key when a provider returns 429. That
path is difficult to exercise deliberately — you have to actually burn a real
provider quota to reach it. Unit tests cover the logic with mocks
(`tests/test_token_exhaustion.py`), but only real traffic proves the provider
returns the rate-limit headers `core/key_manager.py` expects to parse.

It sends large, deliberately distinct prompts so the semantic cache misses and
real tokens get consumed. Rough arithmetic: at a 250K tokens-per-minute quota and
~8K tokens per request, roughly 30 requests will exhaust one key.

### Running it

```bash
export CLIENT_TOKENS=...        # required — /v1/* rejects unauthenticated calls
export ADMIN_TOKENS=...         # optional — enables the key-state readout
python scripts/token_exhaustion.py --requests 30
```

Options:

| Flag | Default | |
|---|---|---|
| `--url` | `http://localhost:8000` | Gateway base URL |
| `--model` | `llama-3.1-8b-instant` | Model to request |
| `--requests` | `30` | How many completions to send |
| `--context-tokens` | `6000` | Approximate filler context per request |
| `--client-token` | `$CLIENT_TOKENS` | Falls back to the first entry of the env var |
| `--admin-token` | `$ADMIN_TOKENS` | Falls back to the first entry of the env var |
| `--timeout` | `60` | Per-request timeout, seconds |

### Reading the output

It ends with one of four verdicts:

- **`ROTATION OBSERVED`** — a 429 was hit and later requests still succeeded. The
  gateway moved to another key. This is the outcome you are looking for.
- **`NO ROTATION`** with rate limits hit — every key is exhausted. Add another key,
  or wait for the window to reset.
- **`NO ROTATION`** with no rate limits — you did not send enough traffic. Raise
  `--requests`.
- **`GATEWAY UNREACHABLE`** — nothing answered. Check the gateway is up.

### Please read before running

- **Only point this at a gateway you own.** It exists to consume your own quota.
- **It costs real money** if your provider keys are on a paid plan. Every request
  is a genuine upstream call; the prompts are unique specifically so the cache
  cannot absorb them.
- It will leave keys marked exhausted until their rate-limit window resets. That
  is the point, but do not run it against anything you need working right now.
