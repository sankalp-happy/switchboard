# SwitchBoard reference documentation

These pages describe how SwitchBoard behaves, part by part, and name the source files so that you
can check them against the code.

To install it and connect a client, start with the [root README](../README.md). To change the code,
read [CONTRIBUTING.md](../CONTRIBUTING.md).

## Orientation

Every chat request takes the same path, whichever API format it arrives in:

```
POST /v1/chat/completions   POST /v1/responses   POST /v1/messages
   │
   ├─ 1. auth        gateway/auth.py          who is calling              → 401 / 403
   ├─ 2. prepare     routing/router.py        which provider and model    → 400
   ├─ 3. limits      gateway/limits.py        may this caller do it now   → 403 / 429
   ├─ 4. cache       cache/redis_client.py    answered before?            → HIT, return
   ├─ 5. router      routing/router.py        choose key and target, fail over
   ├─ 6. provider    providers/*.py           HTTP call to the vendor
   └─ 7. log         core/request_log.py      tokens, cost, timing
```

`complete()` in `gateway/completions.py` runs steps 2 to 7. The other endpoints only translate their
format to and from it.

## Pages

| Page | What it covers |
|---|---|
| [architecture.md](architecture.md) | The components, the path of a request, startup, background tasks |
| [api-reference.md](api-reference.md) | Every HTTP route, with requests, responses, headers and errors |
| [configuration.md](configuration.md) | Every environment variable and important constant |
| [auth.md](auth.md) | Admin and client tokens, limits, budgets, rotation |
| [routing-and-keys.md](routing-and-keys.md) | Aliases, key order, failover, circuit breakers, quotas |
| [caching.md](caching.md) | Exact and semantic matching, what is stored, limits |
| [providers.md](providers.md) | The adapters, translation, and how to add a provider |
| [data-model.md](data-model.md) | The SQLite tables and what is in Redis |
| [observability.md](observability.md) | Request log, costs, metrics, Grafana, logs, alerts |
| [deployment.md](deployment.md) | The Compose stack, hardening, the image |
| [development.md](development.md) | Tests, CI jobs, dependency policy |
| [TODOS.md](TODOS.md) | Known gaps, with the context to work on one |

## Conventions

- Code is cited by file and symbol, never by line number, because line numbers go stale.
- `tests/test_docs.py` fails when a route, setting, metric or test file is missing from the pages
  that list them, or a link is broken. It cannot check prose, so update that by hand.
- Constants are given with their value and the file that defines them.
