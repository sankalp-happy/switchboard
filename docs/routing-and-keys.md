# Routing and keys

`routing/router.py` turns one request into upstream calls until one of them works:

```
model or alias ─► targets (provider + model) ─► each target's keys, best quota first
```

`core/key_manager.py` stores the keys and decides their order. `routing/breaker.py` remembers
which providers are down.

## Which provider and model

`Router.prepare` goes through these steps and stops at the first that fits:

1. The request has a `provider` field. That provider is used, and `model` is sent as it is.
2. `model` is an alias.
3. `model` starts with the name of a known provider and a slash: `anthropic/<model>`. The name is
   removed before sending.
4. The default provider is used: `SWITCHBOARD_PROVIDER`, or `groq`.

Model ids can contain slashes themselves. `openai/gpt-oss-120b` goes to the default provider
as long as no provider is called `openai`. Once you add one, write `groq/openai/gpt-oss-120b`.

An unknown `provider` is a 400 that lists the valid names. Names are lowercase and matched exactly.

## Aliases

An alias is a model name of your own with up to 10 targets. Create or replace it with
`PUT /admin/routes/{alias}` or in the dashboard's Routes tab:

```bash
curl -X PUT http://localhost:8000/admin/routes/fast \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"strategy": "priority", "targets": [
        {"provider": "groq", "model": "openai/gpt-oss-20b"},
        {"provider": "google", "model": "gemini-3.5-flash-lite"}]}'
```

Clients then send `"model": "fast"` without a `provider`. A change applies to the next request.

| Strategy | Order of the targets |
|---|---|
| `priority` | As listed |
| `weighted` | The first is drawn at random by `weight` (1 to 1000, default 1). The others follow as listed |

An alias has up to 64 letters, digits, dots, underscores and hyphens, but no slash. A target names a
provider and a model, not another alias. Embeddings do not accept aliases, because vectors of
different models cannot be compared.

## Order of the keys

`KeyManager.get_keys` returns a provider's enabled keys in this order:

1. Keys whose remaining tokens are not known: never used, reset since, or the provider does not say.
2. Keys with quota left, most tokens first.
3. Used-up keys, soonest reset first. A key is used up at 100 tokens or fewer, or at 0 requests.

A key that cannot be decrypted is skipped with an error in the log. That happens after
`ENCRYPTION_KEY` was changed.

## What happens on a failure

Until the answer has started, a failure moves the request on:

| Failure | Next | Effect on the key or provider |
|---|---|---|
| 429 | Next key | The key counts as used up until its reset time |
| 401 | Next key | **The key is disabled** until you enable it again. Google's 400 "API key not valid" counts as 401 |
| 5xx, timeout, no connection | Next key | One failure for the provider's breaker |
| Connection lost after it was open | Same key once more, then the next key | The second time counts for the breaker |
| Any other error, such as an unreadable answer | Next key | None |
| 400, 422 | **Returned at once** | None. The request itself is at fault |
| Other 4xx, such as 402, 403, 404, 413 | Next target | None. All keys would get the same answer, but another provider may not mind |
| A parameter the adapter cannot translate | Next target | None. Nothing was sent |
| No usable key | Next target | None |
| The target's custom provider was deleted | Next target | None |

For `POST /v1/embeddings` a 401 does not disable the key: it may only lack permission for
embeddings. The next key is tried.

### Targets that are put off

If an alias has several targets, one is moved to the end when

- its provider's circuit breaker is open, or
- all its enabled keys are used up and their reset time is known and still ahead.

It is put off, not dropped. If no other target answers, it is tried after all. With only one
target there is nothing to prefer, so it is always tried.

### Which error the caller sees

When nothing worked, the most useful error is reported, in this order:

1. **429**, with the shortest `Retry-After` of all that were received.
2. Another **4xx** from a provider, with its own message. Not 401: that is about the gateway's key,
   and the caller would think of its own token.
3. **502** "All API keys exhausted", after 5xx answers, lost connections and refused keys.
4. **503** "No usable API key".
5. **400** for a parameter that no target can translate.

Messages from providers are redacted (`redact()` in `core/request_log.py`), so they do not carry
keys. The provider's URL is not shown.

### Streams

A stream fails over in the same way until its first chunk. After that the client holds part of an
answer, so nothing is retried. A failure then becomes an error event. So does a stream that just
stops without a finish reason. When the client disconnects, the upstream request is closed.

## Circuit breakers

Each provider has one breaker.

```
closed ──BREAKER_FAILURES in a row──► open ──cooldown──► half open ──success──► closed
                                       ▲                     │
                                       └──────failure────────┘
```

Only 5xx answers and connection failures count. Any other answer, including a 429 or 404, shows
that the provider is up and sets the count back to 0. While half open, one request at a time is let
through to test the provider.

| Setting | Default |
|---|---|
| `BREAKER_FAILURES` | `5` |
| `BREAKER_COOLDOWN_SECONDS` | `30` |

`GET /admin/health` shows each breaker's state. `switchboard_breaker_open` is the metric.

If `ALERT_WEBHOOK_URL` is set, the gateway sends a message when a breaker opens or closes again, when
a key is disabled, and when a provider has no usable key left (`core/alerts.py`).

## Quota of a key

Quota comes from response headers, so nothing is known about a key before its first answer.

| Header | Used as |
|---|---|
| `x-ratelimit-remaining-tokens`, `x-ratelimit-remaining-requests` | What is left |
| `x-ratelimit-reset-tokens`, `x-ratelimit-reset-requests` | A duration such as `1m6s`, stored as an absolute time. The tokens' reset is used, unless no requests are left |
| `anthropic-ratelimit-*` | Converted to the four above |

A duration that cannot be read counts as 60 seconds. A 429 sets both remaining values to 0. Its
`Retry-After` gives the reset time. Without one, a time already known is kept, or else it is 60
seconds from now.

Every 5 seconds `reset_expired_keys` clears the quota of enabled keys whose reset time has passed.

## Key storage

Provider keys are encrypted with Fernet and `ENCRYPTION_KEY`. The admin API shows them only as
`abcd...wxyz`, or `****` when they are short or cannot be decrypted.

At startup `GROQ_API_KEY` is added if the database has no Groq key. Later changes to that setting have
no effect while a Groq key exists. Keys of all other providers are added through the dashboard or `POST /admin/keys`.

## Trade-offs

- **Quota is known per key, not per model.** If a provider limits each model separately, one model's
  429 also puts off the others on that key.
- **A breaker covers a whole provider.** One failing model can open it for all. A caller who causes
  5xx answers can too. For aliases with other targets, that provider is then avoided for the cooldown.
- **A retry can repeat work.** If a connection is lost before the answer started, the provider may
  already have processed the request, and may charge for both.
- **State is per process.** See [architecture.md](architecture.md#where-state-lives).
- **The size of a request is not compared with the quota left.** A key just above the threshold can
  still answer 429, and then the next key is used.
