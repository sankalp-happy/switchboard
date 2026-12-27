# Development reference

To go from a clone to a passing test run, read [CONTRIBUTING.md](../CONTRIBUTING.md). This page
explains how the tests, CI and scripts work.

## Running things

| Task | Command |
|---|---|
| Install everything | `pip install -r requirements-dev.txt` |
| Run the tests | `pytest` |
| Run one file | `pytest tests/test_clients.py` |
| Try the product without keys, Docker or Redis | `python scripts/demo.py`, then open the link it prints |
| Run the gateway from source | `uvicorn gateway.main:app --reload`, with a `.env` that has the three required [settings](configuration.md#settings) |
| Run the whole stack | `./setup.sh` |
| Measure what the gateway adds to a request | `python scripts/benchmark.py` |

The dashboard in `vis/` is plain HTML, CSS and JavaScript. It has no build step and no dependencies.

## Scripts

None of them is part of the image. Details are in [scripts/README.md](../scripts/README.md).

| Script | What it does |
|---|---|
| `scripts/demo.py` | Starts the real gateway and dashboard on port 8080 against a mock provider, with an alias, two client tokens and a little traffic. The database is temporary and `.env` is not used |
| `scripts/mock_provider.py` | A pretend OpenAI-compatible provider for local work. It can answer slowly (`--latency-ms`) or fail on purpose (`--error-rate`, `--rate-limit-rate`) |
| `scripts/benchmark.py` | Sends the same requests to a mock provider directly and through the gateway, and prints the difference. Results depend on the machine, so measure on yours |
| `scripts/token_exhaustion.py` | Uses up a real provider key on purpose, to watch the switch to the next key. It costs real money on a paid plan. Run it only against a gateway you own |
| `scripts/verify-hardening.sh` | Checks that a running stack is still locked down |
| `scripts/test-container.sh` | Checks that an image runs without root and can write its database. CI runs it |

## Imports

`gateway/` and `routing/` have no `__init__.py`. Python treats them as namespace packages. `pytest.ini`
sets `pythonpath = .`, because a bare `pytest` would otherwise put `tests/` on the path and not the
root, and fail with `No module named 'core'`. `pyrightconfig.json` does the same for editors. Pyright
is not run in CI.

## Tests

A bare `pytest` needs no credentials, Redis or network.

| Setting in `pytest.ini` | Value | Effect |
|---|---|---|
| `addopts` | `-m "not integration"` | Leaves out tests that need live credentials |
| `asyncio_mode` | `strict` | Async tests need `@pytest.mark.asyncio` |
| `testpaths` | `tests` | |
| `pythonpath` | `.` | See above |

Tests marked `integration` call Google's real embedding API. Run them with
`pytest -m integration`, a `GOOGLE_API_KEY` and `redis-server` installed. Without the key they skip themselves. CI only checks
that they can be collected, because pull requests from forks get no secrets.

`tests/test_cache.py` starts a real `redis-server` on a private port. If the program is not installed,
those tests are skipped, so check the summary for skips before you rely on them.

If you add a test that needs a live service, mark it and let it skip:

```python
@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("GOOGLE_API_KEY"), reason="needs a live key")
async def test_something_real():
    ...
```

### Setup in `tests/conftest.py`

**The order of that file matters.** `core/config.py` reads the environment when it is imported, and
`gateway/auth.py` raises if there are no tokens. pytest imports `conftest.py` first, so it sets every
variable before it imports anything from the gateway: a temporary database, a new `ENCRYPTION_KEY`,
empty provider keys, one admin token and two client tokens. `REDIS_URL` always points at a port where
nothing listens, so the tests can never touch your own Redis.

| Fixture | Purpose |
|---|---|
| `clean_db` | Creates the schema, empties `api_keys`, `provider_config` and `model_routes`, and resets the circuit breakers. It does not close the shared connection |
| `mock_upstream` | Replaces only the network under the provider adapters. Adapters, router and gateway run for real. Use it for anything that calls a provider |
| `stub_router` | Makes the router raise at once, to test only whether a request got past the token check |
| `admin_client` | HTTP client with the admin token |
| `client_scope_client` | HTTP client with a client token |
| `raw_client` | HTTP client without a token, to prove that such requests are refused |
| `_close_db_at_session_end` | Closes the database at the end, or pytest would not exit |

The HTTP clients do not run FastAPI's startup and shutdown.

### Test files

| File | Covers |
|---|---|
| `test_abuse.py` | What a hostile or careless caller must not be able to do: dodge a budget, steer a provider, send huge bodies, read keys from errors |
| `test_admin_api.py` | Keys, providers and stats in the admin API, `/health`, and that the version comes from `VERSION` |
| `test_alerts.py` | What triggers an alert, how often it is sent, that it holds no secrets, and the test route |
| `test_analytics.py` | Request log, prices, costs, retention, analytics, and that the Grafana dashboard is valid |
| `test_auth.py` | Token parsing, refusal to start without tokens, which token opens which route, no CORS headers |
| `test_cache.py` | The cache over HTTP and against a real Redis: exact and semantic hits, streams, `Cache-Control`, a dead Redis |
| `test_chat_parameters.py` | Tools, content parts and other parameters reach each provider, and tool calls come back |
| `test_clients.py` | Client tokens: storage, expiry, revoking, rate limits, budgets, allowed models |
| `test_config.py` | Valid ranges of settings, and warnings about unknown names |
| `test_custom_providers.py` | Adding, using and deleting providers, and that stored keys cannot be sent to a new URL |
| `test_dashboard.py` | That the dashboard never inserts untrusted text as HTML, and that its image holds every file it loads |
| `test_docs.py` | That these pages list every admin route, setting, metric and test file, and that relative links work |
| `test_key_manager.py` | Encryption, masking, quota headers, durations, and the order in which keys are tried |
| `test_messages.py` | `/v1/messages` translated for OpenAI-compatible providers |
| `test_models.py` | `/v1/models` and `/v1/embeddings` |
| `test_native_messages.py` | `/v1/messages` passed through to Anthropic, and aliases that mix Anthropic with others |
| `test_ops.py` | `/ready`, startup and shutdown, JSON logs, the container entrypoint, the mock provider |
| `test_provider_routing.py` | Choosing a provider with the `provider` field |
| `test_responses.py` | `/v1/responses` |
| `test_routes.py` | Aliases, fallback between targets, circuit breakers |
| `test_routing.py` | Choosing and switching keys within one provider |
| `test_semantic_cache.py` | What the cache may answer with, checked with fake embeddings and a fake Redis |
| `test_streaming.py` | Streaming, failures before and after the first chunk, clients that disconnect |
| `test_token_exhaustion.py` | The script `scripts/token_exhaustion.py` |
| `test_usage_tracking.py` | Requests and tokens per key and minute |

No test calls a real completion API. That a provider behaves as the mocks do is not covered here.

## CI

`.github/workflows/ci.yml` runs on every pull request and on pushes to `main`. It has read access only.

**`test`** runs on Python 3.11, which the image uses, and on 3.12:

1. Install from `requirements-dev.txt`, run `pytest -v`, and collect the integration tests.
2. Check that the Python files compile and the shell scripts parse.
3. Run `scripts/benchmark.py` with few requests. A failed request fails the step. The speed is not
   judged.

**`docs-drift`** checks `README.md`:

1. It has no unresolved placeholder.
2. Its clone URL is the one in `site/docs.html`.
3. The version in `VERSION` appears in `README.md`, `site/docs.html` and `CHANGELOG.md`.
4. Every path in its "Project Structure" exists.

The lists on the pages in `docs/` are checked by `tests/test_docs.py`, in the `test` job.

**`docker`** builds the image and checks that:

1. It holds neither pytest nor a `.env`.
2. It runs without root on new and existing volumes (`scripts/test-container.sh`).
3. The gateway starts with Compose and passes `scripts/verify-hardening.sh`.

## When you change something

| Change | Also update |
|---|---|
| A setting | `core/config.py`, `.env.example`, `docker-compose.yml`, [configuration.md](configuration.md), `README.md`, `site/docs.html` |
| An admin route | [api-reference.md](api-reference.md), `README.md`, `site/docs.html` |
| A metric | [observability.md](observability.md), `README.md`, `site/docs.html` |
| A test file | The table above, `README.md`, `site/docs.html` |
| A table column | `SCHEMA_SQL` and `ADDED_COLUMNS` in `core/database.py`, [data-model.md](data-model.md) |

Except for the last row and `docker-compose.yml`, `tests/test_docs.py` or `tests/test_config.py` fails
if you forget one.

## Dependencies

`requirements.txt` pins exact versions, so that every install gets what CI tested. Dependabot proposes
updates. `requirements-dev.txt` adds `pytest` and `pytest-asyncio`. The image installs only
`requirements.txt`.

**numpy stays at 2.4.x** as long as Python 3.11 is supported, because numpy 2.5 needs Python 3.12. Raise
it only together with the Python version in `ci.yml` and the `Dockerfile`.
