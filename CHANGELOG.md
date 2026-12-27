# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Behaviour changes to know before upgrading

- **The cache is on without a Google key.** If Redis is reachable, identical requests are now
  answered from it for an hour. Before, nothing was cached without `GOOGLE_API_KEY`. Set
  `CACHE_TTL_SECONDS=0` to turn the cache off.
- **The cache is separate for each caller**, so different tokens no longer share answers and the hit
  rate can fall. Streams are cached too. Entries from older versions are ignored and expire within
  an hour.
- **`X-Cache` has a third value, `BYPASS`**, for requests that do not use the cache.
  `switchboard_cache_misses_total` no longer counts them, so hit rates calculated from it change.
- **A model name that starts with a provider's name and a slash goes to that provider.** With
  OpenRouter as the default provider, for example, `google/some-model` now goes to Google. Send
  `provider` in the request to avoid this.
- **Failures have other status codes.** An unknown provider is 400, no usable key is 503, and rate
  limits on every key are 429 with `Retry-After`. All three were 502.
- **Every `/v1` error has the shape its client library expects**: `{"error": {"message", "type"}}`
  instead of `{"detail"}`, or Anthropic's shape on `/v1/messages`. A malformed body is now 400, as at
  OpenAI, instead of 422. `/admin` errors still have `{"detail"}`.
- **Settings are checked at startup.** A value out of range stops the gateway. A name in `.env` that
  is not a setting causes a warning.
- **The gateway container no longer runs as root.** The server runs as user 10001. The entrypoint
  changes the owner of files in `/app/data`, also in existing volumes.
- **Request metadata is stored in SQLite for 90 days**: client, model, tokens, cost and timing,
  never prompts or answers. `REQUEST_LOG_RETENTION_DAYS` changes the period; the minimum is 31.
- **Redis is limited to 512 MB** in Compose and drops the least used entries when it is full.
- **Request bodies over 32 MB are refused** with 413, and model names over 200 characters with 400.
- **A 400 from Google that says the API key is not valid disables that key**, as a 401 does.

Not changed: `/metrics` still needs an admin token, and the names and labels of existing metrics are
the same. `ADMIN_TOKENS` and `CLIENT_TOKENS` work as before. The database is updated at startup.

### Added

- **Client tokens** (`/admin/clients`), each with an optional expiry date, limits on requests and
  tokens per minute, a daily or monthly budget and a list of allowed models. Changes apply from the
  next request on. Only a hash of the token is stored.
- **Model aliases** (`/admin/routes`). An alias has a list of providers and models to try, in order
  or by weight.
- **Circuit breakers.** A provider that keeps failing is tried last for a while. `GET /admin/health`
  shows the state. Settings: `BREAKER_FAILURES` and `BREAKER_COOLDOWN_SECONDS`.
- **Anthropic's Messages API**: `POST /v1/messages` and `/v1/messages/count_tokens`, for the
  Anthropic SDKs and Claude Code. Requests to Anthropic are passed through unchanged, and other
  providers get a translation.
- **OpenAI's Responses API**: `POST /v1/responses`, translated for every provider. It stores nothing.
- **`GET /v1/models`, `GET /v1/models/{id}` and `POST /v1/embeddings`.**
- **`provider/model` as a model name**, instead of the extra `provider` field.
- **Exact matches in the cache**, which need no Google key, cached streams, the `X-Cache-Type`
  header, and `Cache-Control: no-cache` and `no-store` on requests. `GET` and `DELETE /admin/cache`
  show and empty it. Settings: `CACHE_TTL_SECONDS` and `CACHE_SIMILARITY_THRESHOLD`.
- **Request log, costs and reports**: `/admin/requests`, `/admin/analytics` and `/admin/prices`,
  with list prices for some models to start from. Prompt-cache tokens are priced separately.
- **`X-Request-ID`** on every answer that reached the request log. Callers can send their own.
- **Webhook alerts** for refused keys, providers that go down or recover, and budgets that run out.
  Setting: `ALERT_WEBHOOK_URL`. `POST /admin/alerts/test` sends a test message.
- **Five metrics**: requests, cost, time to first token, fallbacks and open circuit breakers, with
  panels in the Grafana dashboard.
- **`GET /ready`**, which is 503 unless the database answers. The container's health check uses it.
- **JSON logs** with `LOG_FORMAT=json`.
- **Scripts**: `demo.py` shows the whole product without keys or Docker, `mock_provider.py` is a
  pretend provider, `benchmark.py` measures what the gateway adds to a request, and
  `test-container.sh` checks the image.
- **Custom providers** (`/admin/providers`). Any OpenAI-compatible service can be added by name and
  base URL, without a restart.
- **Streaming.** `stream: true` returns server-sent events for every provider; in 0.2.0 it was
  ignored. A stream that fails part-way ends with an `error` event and no `[DONE]`.
- **Tool calling and content parts**, including images, for every provider.
- **Every other chat parameter reaches the provider**, `max_tokens` included. For Claude, a
  parameter that cannot be translated is refused with 400. Before, unknown ones were dropped.

### Changed

- **The dashboard is new**, with tabs for Overview, Requests, Clients, Routes, Provider keys, Prices
  and Playground.
- **Semantic matching compares only the last user message.** Everything before it, and any numbers
  in it, must be identical.
- **Failover goes further.** After 402, 403, 404 or 413 the alias's next target is tried. Quota
  headers from Anthropic are used, and keys that have no requests left are tried last.
- **Connections to providers are reused** between requests.
- **`/health` asks Redis each time**, instead of reporting what was found at startup.
- **SQLite no longer waits for the disk on every write.** A power cut can lose the last moments of
  data, but does not damage the file.
- **`POST /admin/keys` returns 400 for a provider that does not exist.** It used to store the key.
- **`GET /admin/providers` lists every provider**, including those without keys.
- **An unknown `SWITCHBOARD_PROVIDER` is logged at startup** instead of stopping the gateway, since
  it may name a provider that is yet to be added.
- **`temperature` no longer defaults to 0.7.** Unset now means the provider's default.
- **A provider's 4xx answer is passed on** with its status and message, instead of as a 502.
- **The read timeout for providers is 120 seconds**, up from 30. The latency histogram gained
  buckets for 60 and 120 seconds.

### Fixed

- **Claude's replies are no longer cut off at 1024 tokens or reduced to their first content block.**
  The limit is the caller's `max_tokens`, or 8192 when unset.
- **Failover no longer skips a healthy key.** Every enabled key is tried once, the best one first.
- **The cache no longer returns another model's answer.** Model, provider and all parameters must
  match.
- **Only complete answers are cached.** One that was cut off by a token limit is not.
- **A key that cannot be decrypted is skipped** instead of failing the request.
- **A request sent on a connection the provider had just closed is retried** once with the same key.
- **A 429's `Retry-After` is respected** when deciding when to use the key again.
- **Documentation corrected against the code**, and `tests/test_docs.py` fails when the two disagree
  on routes, settings, metrics, test files or links.

### Security

- **One caller can no longer receive an answer cached for another.**
- **The gateway process has no root privileges**, and Compose drops the container's other
  capabilities.
- **Errors no longer show provider keys or provider URLs** to callers.
- **Oversized bodies and unknown HTTP methods are refused** before the token is checked, so callers
  without a token cannot fill the memory or create new metric series.

## [0.2.0] — 2026-08-22

First release with a license. SwitchBoard's repository was already public but carried no
`LICENSE` file, which meant it was legally unusable despite the README inviting people to
clone it. This release fixes that and makes the project contributor-ready.

The version number is 0.2.0 rather than 0.1.0 because `/health` has been reporting
`0.2.0` for some time; this adopts what the API already claimed rather than regressing it.

### Added

- **`LICENSE` — MIT.** The project is now legally usable, forkable, and deployable.
  Contributions are accepted under the same license, stated explicitly in
  `CONTRIBUTING.md` since MIT has no inbound-contribution clause of its own.
- **`CONTRIBUTING.md`** — clone to passing test run in about five minutes, with no API
  keys and no Redis. Documents the two test tiers.
- **`SECURITY.md`** — private vulnerability reporting via GitHub advisories, response
  expectations, and an explicit scope. Previously a researcher had nowhere to send a
  report except a public issue.
- **`CODE_OF_CONDUCT.md`** — Contributor Covenant 2.1.
- **Continuous integration** (`.github/workflows/ci.yml`) — the test suite runs on
  Python 3.11 and 3.12 for every pull request. It also checks that `README.md` and
  `site/docs.html` have not drifted, that every path named in the README's Project
  Structure actually exists, that the Docker image builds, and that the production image
  contains neither `pytest` nor `.env`.
- **Issue and pull request templates**, plus Dependabot for pip, GitHub Actions, and
  Docker.
- **`pytest.ini`** — registers an `integration` marker and excludes it by default, so a
  bare `pytest` is green on a fresh clone with nothing configured.
- **`requirements-dev.txt`** — test dependencies split out of the runtime set. The
  production image no longer ships a test runner.
- **`VERSION`** — single source of truth for the release number, read by `/health` and
  asserted by CI against the README, the docs site, and this file.
- **`CHANGELOG.md`** — this file.
- **`scripts/README.md`** — documents both operator scripts, including what
  `token_exhaustion.py` costs to run.
- **Unit tests for the semantic cache threshold.** The 0.9 cosine gate, the
  no-credentials bypass path, and the empty-prompt short circuit are now covered with
  mocked embeddings, so they run in CI without a Google API key.
- **Tests for `scripts/token_exhaustion.py`** — payload generation, argument parsing,
  and 429-then-recovery rotation detection over a mocked transport.
- **README sections: Data handling, Limitations, Contributing.** Data handling states
  plainly that semantic caching sends prompt text to Google and retains it in Redis for
  an hour, and that leaving `GOOGLE_API_KEY` unset disables it.

### Changed

- **`/health` reads the version from `VERSION`** instead of a hardcoded string literal.
- **Dockerfile base image is pinned to a digest** rather than the floating
  `python:3.11-slim` tag.
- **`scripts/token_exhaustion.py` rewritten.** It generates its context instead of
  reading a file that was never committed, sends the `Authorization` headers the gateway
  has required since authentication landed, takes `--url` / `--requests` /
  `--context-tokens` rather than hardcoded constants, uses neutral prompts, and reports
  "gateway unreachable" instead of advising you to send more requests when nothing is
  listening.
- **`.dockerignore`** excludes tests, scripts, the marketing site, and project docs from
  the gateway image.
- **README corrections** from a full claim audit against the source:
  - The Quick Start clone command was a literal `<your-org>` placeholder.
  - Project Structure listed a `project_info.md` that does not exist, and omitted
    `google_provider.py`, `anthropic_provider.py`, `auth.py`, `site/`, and `scripts/`.
  - The Admin API table was missing `GET /admin/keys/usage`.
  - The `curl` example passed `$ADMIN_TOKENS` as a bearer token, but that variable is a
    comma-separated list — with more than one token configured it would 403.
  - `/metrics` and `/openapi.json` are documented as admin-guarded, which they have been
    since the hardening work but the README did not say.
  - The "drop-in OpenAI-compatible" claim is scoped to what is actually implemented.

### Removed

- **Three unused dependencies.** `streamlit` and `groq` were imported nowhere in the
  tree, and `requests` existed only for the one script, which now uses the `httpx`
  already required at runtime. Runtime dependencies are pinned exactly.

### Security

- Documented that `"stream": true` is silently downgraded to a non-streamed response
  rather than rejected, so nobody builds on an assumption that does not hold.

## [0.1.0]

Pre-release development. No published release; see the git history.

[Unreleased]: https://github.com/sankalp-happy/switchboard/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/sankalp-happy/switchboard/releases/tag/v0.2.0
