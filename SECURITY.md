# Security Policy

SwitchBoard holds provider API keys. It encrypts them at rest with Fernet, stores them in
SQLite, and guards every route except `/health`, `/ready` and the empty `/docs` page behind
a token. Security reports therefore matter more here than for most small projects. Thank
you for taking the time.

## Reporting a vulnerability

**Use GitHub's private vulnerability reporting.** Go to the
[Security tab](https://github.com/sankalp-happy/switchboard/security/advisories/new)
and open a draft advisory. It is private between you and the maintainers until we
publish it, and it gives us a place to work on a fix and credit you properly.

**Please do not open a public issue for a security problem.** A public issue tells
everyone running SwitchBoard about the hole at the same moment it tells us.

What helps in a report:

- The version or commit SHA you tested against
- How SwitchBoard was deployed (Docker Compose via `./setup.sh`, or a manual run)
- Steps to reproduce, ideally a `curl` that shows the behaviour
- What an attacker gets out of it

## What to expect

| | |
|---|---|
| First response | Within 7 days |
| Assessment and severity | Within 14 days |
| Fix for a confirmed high-severity issue | Targeted within 30 days |

This is a small project, not a vendor with an on-call rotation. If a deadline
slips we will say so in the advisory thread rather than go quiet.

We will credit you in the advisory and the changelog unless you would rather stay
anonymous.

## Supported versions

| Version | Supported |
|---------|-----------|
| 0.2.x   | Yes       |
| < 0.2   | No        |

Only the latest minor release gets fixes. There are no long-term support branches.

## Scope

**In scope**

- Authentication and authorization bypass on `/v1/*`, `/admin/*`, `/metrics`, or `/openapi.json`
- Recovering plaintext provider API keys from the database, logs, metrics, or an error response
- Getting around a client token's rate limit, budget, expiry or list of allowed models, beyond
  the known inaccuracies below
- Anything that leaks one caller's data to another caller
- Injection, SSRF, or path traversal reachable from a request
- Weaknesses in the container or Compose defaults that expose secrets

**Out of scope**

- Anything requiring an attacker to already hold a valid `ADMIN_TOKENS` value. Admin
  tokens are full control by design.
- Vulnerabilities in the LLM providers themselves. Report those to the vendor.
- Denial of service from sending a lot of traffic with a token that has no limits, such as
  the entries of `CLIENT_TOKENS`.
- Anything that needs an attacker to already have shell access to the host.
- Missing hardening that is documented as a known limitation in the README.

## Known limitations

These are tracked in [TODOS.md](docs/TODOS.md), so they need no report:

- **Limits are not exact.** Long replies can go over a budget or a limit on tokens per minute, and
  limits start from zero when the gateway restarts.
- **A caller can open a provider's circuit breaker** with requests that make the provider answer
  5xx. For 30 seconds, aliases then prefer their other targets.
- **Refused requests still write a row** to the request log, so a caller with a valid token can make
  the database grow.
- **Prometheus holds a full admin token**, in `prometheus/scrape_token`.

## Running SwitchBoard safely

- Never commit `.env`. It is gitignored, and it holds `ENCRYPTION_KEY`, which decrypts
  every stored provider key.
- Do not bind-mount the repo into the gateway container. `docker-compose.yml` explains
  why, and `scripts/verify-hardening.sh` fails if you re-add it.
- Do not expose the gateway directly to the internet without a reverse proxy that
  terminates TLS. Bearer tokens over plain HTTP are readable in transit.
- Give each application its own client token (`/admin/clients`) with a budget and a rate limit.
  Entries of `CLIENT_TOKENS` have no limits.
- Leave the container's entrypoint in place. It starts as root to fix the ownership of the data
  volume, then runs the server as user 10001.
- If you set `GOOGLE_API_KEY`, questions are sent to Google for the cache. See
  [Data handling](README.md#data-handling).
- Treat `ALERT_WEBHOOK_URL` as a secret: anyone who has it can post to that channel.
- Rotate `ADMIN_TOKENS` and `CLIENT_TOKENS` by adding the new value, migrating callers,
  then removing the old one. Both settings accept a comma-separated list for exactly this.
