# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Custom providers.** `POST /admin/providers`, or the dashboard's Key Management tab, adds
  any OpenAI-compatible service by name and base URL, with no restart. Keys, failover,
  streaming and metrics work as for the built-in three. `DELETE /admin/providers/{name}`
  removes one along with its keys.
- **Streaming.** `stream: true` returns server-sent events in the OpenAI chunk format for all
  three providers; in 0.2.0 it was silently ignored. Keys fail over until the first chunk is
  sent. After that a failure, or a stream that ends without a finish reason, reaches the
  client as an `error` event with no `[DONE]`, so a cut-off answer never looks complete.
  When the client disconnects, the request to the provider is closed. Streams bypass the
  semantic cache and are counted in metrics and per-key usage.
- **Tool calling, on all three providers.** `tools`, `tool_choice`, `tool_calls`, `tool`
  messages and null `content` are accepted, and tool calls are returned. Anthropic requests
  and responses are translated both ways.
- **Content parts**, including images.
- **`tests/test_docs.py`** fails when the docs miss or invent a route, setting, metric or test
  file, or contain a broken relative link.
- **Every other chat parameter reaches the provider**, `max_tokens` included. The Anthropic
  adapter returns HTTP 400 for a parameter it cannot translate. Previously anything
  SwitchBoard did not know was silently dropped.

### Changed

- **The dashboard's Test Query tab can use any provider and model.** It offered three fixed
  Groq models, and always sent `temperature: 0.7`, which current Claude models reject.
- **`POST /admin/keys` returns 400 for a provider that does not exist.** It used to store the
  key, and every request to that provider then failed. The dashboard offered two such
  providers, OpenAI and Local; its list now comes from the gateway.
- **`GET /admin/providers` lists every provider**, including those without keys, with the
  `base_url` of custom ones.
- **An unknown `SWITCHBOARD_PROVIDER` is logged at startup** instead of stopping the gateway,
  since it may name a custom provider that is yet to be added.
- **`temperature` no longer defaults to 0.7.** Unset now means the provider's default.
  Anthropic requests used to be sent 0.7, which current Claude models reject.
- **A provider's 4xx response is passed on** with its status and message, in the OpenAI
  error shape, instead of as a generic 502.
- **Upstream read timeout raised from 30 to 120 seconds**, because completions are no longer
  capped at 1024 tokens on Anthropic. The latency histogram gained 60s and 120s buckets.
- **Groq and Google share one adapter**, `providers/openai_compat.py`.

### Fixed

- **Anthropic replies are no longer cut off at 1024 tokens or reduced to their first content
  block.** The limit is the caller's `max_tokens`, or 8192 when unset.

- **Documentation corrected against the code.** The docs site said the gateway had no
  authentication and no license, its examples sent no token, and the manual setup steps left out
  four required secrets. All pages now say that `ANTHROPIC_API_KEY` in `.env` has no effect on
  requests.
- **Failover no longer skips a healthy key.** When the best key was not the first one in
  the database, the first key was never tried, and the request failed with a key still
  available. The router now tries the best key first and then every other enabled key
  exactly once.
- **The semantic cache no longer returns another model's answer.** A hit now requires the
  same model, the same provider and the same request parameters. Previously any prompt that
  was similar enough matched, whichever model had answered it. Existing cache entries do
  not record this information, so they count as misses until they expire.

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
