# Authentication

Tokens are checked in `gateway/auth.py`. Limits are checked in `gateway/limits.py`.

## Three kinds of token

| Token | Where it comes from | Opens | Limits |
|---|---|---|---|
| Admin token | `ADMIN_TOKENS` in the environment | Everything: `/admin/*`, `/metrics`, `/openapi.json` and `/v1/*` | none |
| Environment client token | `CLIENT_TOKENS` in the environment | `/v1/*` | none |
| Database client token | `POST /admin/clients`, or the Clients tab of the dashboard | `/v1/*` | Expiry, requests and tokens per minute, a budget, allowed models. All optional |

Admin tokens also work on `/v1/*`, so that the dashboard's Playground needs only one token. A client
token never opens an admin route. `require_admin` looks at `ADMIN_TOKENS` only.

Give each application its own database token. You can then limit it, see what it costs, and revoke it
without touching the others.

```
Authorization: Bearer <token>        (on /v1/*, x-api-key: <token> if there is no Authorization)
          |
          v
  missing or malformed  ------------------------------------------>  401
          |
          v
  require_admin    in ADMIN_TOKENS                      --> pass, else 403
  require_client   in ADMIN_TOKENS or CLIENT_TOKENS     --> pass
                   in client_keys, enabled, not expired --> pass, else 403
                   the database cannot be asked         --> 503
```

## Status codes

| Code | Condition | Detail |
|---|---|---|
| 401 | No token, not `Bearer <x>`, or an empty token | Explains the expected format and sends `WWW-Authenticate: Bearer` |
| 403 | The token is unknown, disabled or expired. Or a client token on an admin route | `Invalid credentials`. It does not say which |
| 503 | The database could not look up the token | `Could not verify credentials`. Environment tokens are checked first and keep working |

A rejected token is logged as a warning, with its kind and never with its value.

`x-api-key` is used only if there is no `Authorization` header at all. With a malformed
`Authorization` header the answer is 401, whatever `x-api-key` says.

## Environment tokens

Both settings hold a comma-separated list. Spaces, empty entries and duplicates are dropped. They
are read once, when the gateway starts, so a change needs a restart.

**The gateway refuses to start if either list is empty.** `validate_auth_config()` raises when
`gateway/auth.py` is imported. A missing token must never mean "no authentication". The check is not
in FastAPI's startup hook, because the test client does not run that hook.

Tokens are compared in constant time, and every token in the list is compared even after a match. So
the time an answer takes does not tell which token matched.

### Rotating one

1. Append a new token: `ADMIN_TOKENS=old_token,new_token`.
2. Restart the gateway. Both now work. With Compose use `docker compose up -d`, because
   `docker compose restart` keeps the old environment.
3. Move callers to the new token.
4. Remove the old one and restart again.

Generate a token with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

`prometheus/scrape_token` holds the first entry of `ADMIN_TOKENS`. Update it when you rotate, or
Prometheus gets 403 once the old token is gone. Running `./setup.sh` again rewrites it.

## Database client tokens

Create one:

```bash
curl http://localhost:8000/admin/clients \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "support-bot", "rpm_limit": 60, "budget_usd": 25, "allowed_models": ["fast"]}'
```

The answer holds the token, `sb-` followed by 43 random characters. **It is shown once.** The
database keeps only its SHA-256 hash and its first 8 characters, so that you can recognise it. A
lost token cannot be recovered. Create a new one.

The token is looked up on every request. Disabling, deleting or changing a client therefore applies
from its next request on. A request that is already running is not stopped. `last_used_at` is
written at most once a minute.

All fields and their valid ranges are in the [API reference](api-reference.md#client-tokens).

## Limits and budgets

`limits.check` runs after the model has been settled and before the cache is asked. So a cached
answer also counts as a request, and is also refused once a budget is spent. The checks run in this
order:

| Check | Refused with |
|---|---|
| `allowed_models` | 403, code `model_not_allowed` |
| Fields that steer the provider | 400, `param` names the field |
| The model has a price (only with a budget) | 403, code `model_not_priced` |
| `budget_usd` is spent | 429, code `insufficient_quota`, no `Retry-After` |
| Running requests may use up the rest of the budget | 429, code `rate_limit_exceeded`, `Retry-After: 1` |
| `rpm_limit` and `tpm_limit` | 429, code `rate_limit_exceeded`, with `Retry-After` |

They apply to chat completions, responses, messages and embeddings. `/v1/models` and
`/v1/messages/count_tokens` use up no limit.

### Allowed models

Each entry is a pattern with the wildcards `*`, `?` and `[...]`. Case matters.

- **An entry with a slash always names the provider first.** `groq/*` allows every model of Groq.
  Groq's model `openai/gpt-oss-120b` must be written `groq/openai/gpt-oss-120b`.
- An entry without a slash is compared with the model name alone, on any provider. `gemini-*` allows
  every model whose name starts that way.
- An alias is compared by its own name. Allowing the alias allows all of its targets, even if they
  are not in the list. Allowing only the targets does not allow the alias.
- An empty list or `null` allows everything.

### Fields that steer the provider

Some providers let a request name other models or a dearer service. A token with a budget or a model
list may therefore not send `models`, `route` or `speed`, nor a `service_tier` other than `auto`,
`default`, `flex` or `standard_only`. Tokens with neither may.

### Requests per minute

Counts the requests that were let through in the last 60 seconds, not in a calendar minute. Refused
requests do not count. Requests that failed at the provider do.

### Tokens per minute

Counts prompt and reply tokens of requests that finished in the last 60 seconds. Cache hits add no
tokens. While a request runs, an estimate is held for it: its prompt, at 4 bytes per token, plus its
`max_tokens`, but at most 1000 tokens per reply. `n` multiplies the reply part.

- A request is refused if the tokens counted and held so far have reached the limit. Its own size is
  not compared with the limit. A single large request can therefore pass it, and the next ones wait.
- Images and files are not part of the estimate.

### Budgets

`budget_usd` limits what a token may cost per `budget_period`. A `day` starts at midnight UTC, a
`month` on the first of the month, UTC. Changing the period or the amount applies at once to what
was already spent. The sum comes from the [request log](observability.md#request-log).

- **Every model must have a price.** Otherwise the budget could be avoided by choosing a model whose
  cost is unknown. For an alias, every target needs one. Add prices with `PUT /admin/prices`.
- A cost is fixed when the request ends. Changing a price later does not change what was spent.
- **A budget can be overshot.** While a request runs, its estimated cost is held, so many requests at
  once pass the budget only by a little. But no one knows a reply's length in advance: at most 1000
  tokens are held per reply, and longer replies cost more than that. Images are not estimated
  either.
- A request is let through as long as less than the budget is spent and held. Its own estimate is
  not added first, so the last request may pass the line.
- If a stream is cut off before the provider reported its usage, tokens are estimated at 4 bytes
  each and charged. Hanging up early does not make an answer free.
- Cache hits cost nothing. Refused requests cost nothing.
- If a provider answers without reporting usage, and not as a stream, the cost is unknown and does
  not count.
- Costs come from your price table, not from the provider's invoice. Prices that depend on the
  prompt's length are not modelled.

### Where the limits live

The minute windows and the held estimates are in the memory of the process. They start empty after a
restart, and two processes would each allow the full limit. Run one process. Budgets are summed from
the database and survive a restart.

## Routes without a token

- `GET /health`: healthchecks depend on it. It shows a version and whether Redis answers.
- `GET /ready`: for orchestration. It shows only whether the database answers.
- `GET /docs`: an empty Swagger page. A browser cannot send a token when it opens a page, so the page
  is open and the schema behind it, `/openapi.json`, is not.

Two checks run before any token is looked at (`RequestGuard` in `gateway/main.py`): a body over 32 MB
gets 413, and an unknown HTTP method gets 405.

## Known gaps

- **Prometheus holds an admin token.** `/metrics` has no token of its own, so the Prometheus
  container could also call `/admin/*`. A comment beside the route in `gateway/main.py` suggests a
  separate `METRICS_TOKENS` setting.
- **Admin tokens have no names or limits.** Every admin can do everything. The request log tells them
  apart only by the start of a hash, such as `admin-1f3a`.
- Open work is tracked in [TODOS.md](TODOS.md).
