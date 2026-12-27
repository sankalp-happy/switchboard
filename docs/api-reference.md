# API reference

Base URL is the gateway itself (`http://localhost:8000` by default). Every route except
`/health` and the `/docs` shell requires a bearer token — see [auth.md](auth.md).

## Route table

| Method | Path | Guard | Handler |
|---|---|---|---|
| POST | `/v1/chat/completions` | `require_client` | `chat_completions` in `gateway/main.py` |
| GET | `/health` | none | `health_check` in `gateway/main.py` |
| GET | `/metrics` | `require_admin` | `Instrumentator` in `gateway/main.py` |
| GET | `/openapi.json` | `require_admin` | `openapi_schema` in `gateway/main.py` |
| GET | `/docs` | none (empty shell) | `swagger_ui` in `gateway/main.py` |
| POST | `/admin/keys` | `require_admin` | `add_key` in `gateway/admin.py` |
| GET | `/admin/keys` | `require_admin` | `list_keys` in `gateway/admin.py` |
| DELETE | `/admin/keys/{key_id}` | `require_admin` | `delete_key` in `gateway/admin.py` |
| PATCH | `/admin/keys/{key_id}` | `require_admin` | `toggle_key` in `gateway/admin.py` |
| GET | `/admin/keys/usage` | `require_admin` | `keys_usage` in `gateway/admin.py` |
| GET | `/admin/providers` | `require_admin` | `list_providers` in `gateway/admin.py` |
| POST | `/admin/providers` | `require_admin` | `create_provider` in `gateway/admin.py` |
| DELETE | `/admin/providers/{name}` | `require_admin` | `remove_provider` in `gateway/admin.py` |
| GET | `/admin/stats` | `require_admin` | `get_stats` in `gateway/admin.py` |

`/redoc` is deliberately absent: ReDoc has no clean way to attach an auth header to its
schema fetch, and the schema is admin-guarded.

---

## POST /v1/chat/completions

OpenAI-compatible chat completion. Accepts either a client or an admin token.

### Request body — `ChatCompletionRequest` (`core/schemas.py`)

| Field | Type | Default | Notes |
|---|---|---|---|
| `model` | `str` | required | Passed through to the provider verbatim |
| `messages` | `List[ChatMessage]` | required | `role`, `content` (string, list of content parts, or null), `tool_calls`, `tool_call_id` |
| `temperature` | `float?` | unset | Unset means the provider's default. Current Claude models reject values below 1 |
| `max_tokens`, `max_completion_tokens` | `int?` | unset | Anthropic requires a limit, so it gets 8192 when both are unset |
| `tools`, `tool_choice`, `parallel_tool_calls` | | unset | OpenAI shape for every provider |
| `n` | `int?` | unset | 1 to 128. Groq and Anthropic accept only 1 |
| `stream`, `stream_options` | `bool?`, `object?` | `false` | See [Streaming](#streaming) |
| `provider` | `str?` | `null` | `groq`, `google`, `anthropic`, or a custom provider. Falls back to `SWITCHBOARD_PROVIDER` |
| anything else | | | Kept and passed to the adapter. Never silently dropped |

Groq, Google and custom providers receive every field as sent and reject what they do not support. Anthropic
requests are translated, and a field without an equivalent is rejected with 400. See
[providers.md](providers.md#anthropic).

`provider` is stripped from the payload before it is forwarded upstream
(`model_dump(exclude={"provider"})`), so it never leaks to the vendor.

### Response body — `ChatCompletionResponse` (`core/schemas.py`)

```json
{
  "id": "chatcmpl-...",
  "object": "chat.completion",
  "created": 1756000000,
  "model": "llama-3.1-8b-instant",
  "choices": [
    {"index": 0, "message": {"role": "assistant", "content": "..."}, "finish_reason": "stop"}
  ],
  "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
}
```

When the model calls tools, `message.tool_calls` is present, `content` may be `null`, and
`finish_reason` is `tool_calls`. Extra fields a provider returns are passed through.

### Response headers

| Header | Set on hit | Set on miss | Meaning |
|---|---|---|---|
| `X-Cache` | `HIT` | `MISS` | Whether the semantic cache served it |
| `X-Semantic-Similarity` | always | only if a comparison ran | Cosine similarity of the closest cached prompt, 4 decimal places |
| `X-Provider` | no | yes | Which provider served the completion |
| `X-Latency-Ms` | no | yes, except streams | Upstream response time, 1 decimal place |

`X-Provider` and `X-Latency-Ms` are absent on a cache hit because no provider was called.
`X-Semantic-Similarity` is omitted on a miss when no comparison happened at all — an empty
prompt, a request that uses tools or content parts, or the cache disabled because
`GOOGLE_API_KEY` is unset.

### Status codes

| Code | When |
|---|---|
| 200 | Success, from cache or provider |
| 400 | A parameter the Anthropic adapter cannot translate |
| other 4xx | The provider rejected the request. Its status and error message are passed on |
| 401 | Missing or malformed `Authorization` header |
| 403 | Well-formed token that is not in `CLIENT_TOKENS` union `ADMIN_TOKENS` |
| 422 | Body fails Pydantic validation |
| 502 | Provider call failed, every key for the provider is exhausted, it has no enabled key, or its name is unknown |

### Error shape

Rejected parameters and provider 4xx responses use the OpenAI error shape:

```json
{"error": {"message": "Parameter 'seed' is not supported for provider 'anthropic'.",
           "type": "unsupported_parameter", "param": "seed"}}
```

### Streaming

`stream: true` returns `text/event-stream` in the OpenAI chunk format, for every provider:

```
data: {"id": "...", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": null}], ...}

data: {"id": "...", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], ...}

data: [DONE]
```

With `stream_options: {"include_usage": true}`, one more chunk before `[DONE]` carries `usage`
and an empty `choices` list.

**`[DONE]` means the answer is complete.** A failure before the first chunk is an ordinary HTTP
error, after the other keys have been tried. A failure after it cannot change the status code
any more, so the stream ends with an error event and no `[DONE]`:

```
data: {"error": {"message": "The provider's stream failed before it finished: ...", "type": "upstream_error"}}
```

This covers dropped connections, errors the provider sends inside the stream, 120 seconds of
silence, and a stream that ends without a `finish_reason`. OpenAI clients raise an exception
for it. The gateway does not retry, because the client already holds part of an answer.

Streams bypass the semantic cache, so `X-Cache` is always `MISS`. `X-Provider` is set;
`X-Latency-Ms` is not, because the headers are sent before the total time is known. When the
client disconnects, the request to the provider is closed.

---

## GET /health

Needs no token, because healthchecks and orchestration depend on it. The only other open route is
the empty `/docs` shell.

```json
{"status": "ok", "version": "...", "cache": "ok"}
```

| Field | Values |
|---|---|
| `status` | always `"ok"` |
| `version` | read from the `VERSION` file at import; `"unknown"` if unreadable |
| `cache` | `"ok"`, `"unavailable"`, or `"unknown"` before the startup probe has run |

**Always returns HTTP 200**, even when `cache` is `"unavailable"`, so a degraded cache does
not fail a container healthcheck. Check the field, not the status code. `cache` tracks Redis
reachability only — a missing `GOOGLE_API_KEY` disables semantic caching but still reports
`ok` here, because Redis itself is fine.

---

## GET /metrics

Prometheus exposition format, behind `require_admin`. See [observability.md](observability.md)
for the metric list and why this route is guarded.

## GET /openapi.json and GET /docs

`/openapi.json` is admin-guarded — it enumerates every admin route, including the request
body for adding a provider key. `/docs` is an unauthenticated static Swagger shell carrying
no data: a browser navigating to it cannot send an `Authorization` header, so guarding the
page itself would make it unloadable. Its inline JS prompts for the token, stores it in
`localStorage` under `switchboard_admin_token`, and attaches it when fetching the schema.

---

## Admin API

All routes are mounted under `/admin` with `Depends(require_admin)` declared **on the
router** (`gateway/admin.py`), not on the `include_router()` call — so the guard travels
with the routes through any remount or refactor.

### POST /admin/keys

Request `AddKeyRequest`:

```json
{"provider": "groq", "api_key": "gsk_...", "label": "personal-key"}
```

`label` defaults to `""`. `provider` is lowercased before storage. Response:

```json
{"id": 3, "message": "Key added successfully"}
```

Returns 400 if `provider` is neither built in nor added through `POST /admin/providers`. Raises
`RuntimeError` (rendered as 500) if `ENCRYPTION_KEY` is unset.

### GET /admin/keys

Optional `?provider=groq` filter. Returns every column of `api_keys` **except**
`api_key_encrypted`, which is deleted from the dict and replaced by `api_key_masked`
(first 4 and last 4 characters, or `****` for keys of 10 characters or fewer).

```json
{"keys": [{"id": 1, "provider": "groq", "label": "env-default", "is_enabled": 1,
           "api_key_masked": "gsk_...aB2c", "rate_limit_remaining_tokens": null,
           "rate_limit_resets_at": null, "last_used_at": null, "created_at": "..."}]}
```

If a row fails to decrypt, `api_key_masked` is `"****"` rather than an error — one key
encrypted under a rotated `ENCRYPTION_KEY` does not break the whole listing.

### DELETE /admin/keys/{key_id}

`{"message": "Key deleted"}`, or 404 `{"detail": "Key not found"}`. The foreign key on
`key_usage_buckets` cascades, so the key's usage history is deleted with it.

### PATCH /admin/keys/{key_id}

Body `{"is_enabled": true}` or `{"is_enabled": false}`. Returns `{"message": "Key enabled"}`
or `{"message": "Key disabled"}`, or 404. Disabled keys are excluded from every selection
query — this is also the mechanism the router uses to retire a key that returned 401.

### GET /admin/keys/usage

Per-key token and request counts over two windows, built by calling `get_usage_stats(1440)`
and `get_usage_stats(1)` and merging them by key id. Keys with no traffic appear with zeros
(the underlying query is a `LEFT JOIN`).

```json
{"keys": [{"id": 1, "label": "env-default", "provider": "groq",
           "last_24h": {"request_count": 42, "total_tokens": 91234},
           "last_1m":  {"request_count": 2,  "total_tokens": 3120}}]}
```

Bucket resolution is one minute, so `last_1m` is the current minute plus the whole previous
one: between one and two minutes of traffic. Retention is 25 hours, so `last_24h`
is always fully covered.

### GET /admin/providers

Every provider, built-in and custom, with its key counts. `base_url` is `null` for built-ins.

```json
{"providers": [{"provider": "groq", "base_url": null,
                "total_keys": 3, "enabled_keys": 2, "keys_with_quota": 1}]}
```

`keys_with_quota` counts keys whose `rate_limit_remaining_tokens` is `NULL` (not known,
treated as unlimited) or greater than 100 — the same threshold the router uses. Note it
counts *all* keys matching that quota condition, including disabled ones.

### POST /admin/providers

Adds an OpenAI-compatible provider. Body `{"name": "mistral", "base_url": "https://api.mistral.ai/v1"}`;
returns `{"provider": ..., "base_url": ...}` as stored.

- `name`: 1 to 32 letters, digits, `-` or `_`, stored in lowercase.
- `base_url`: `http` or `https`, with no credentials, query string or fragment. A trailing
  slash or `/chat/completions` is dropped. Private and local addresses are allowed, because
  local model servers are a main use.

422 for a malformed name or URL. 409 if the name is already a provider, or if keys are still
stored under it: together with there being no way to edit a URL, this means a stored key is
never sent to an address that was not there when it was added.

### DELETE /admin/providers/{name}

`{"message": "Provider and its keys deleted"}`, or 404. Built-in providers cannot be deleted.

### GET /admin/stats

```json
{"total_keys": 3, "active_keys": 2,
 "keys": [{"id": 1, "provider": "groq", "label": "env-default", "is_enabled": true,
           "api_key_masked": "gsk_...aB2c",
           "rate_limit_remaining_tokens": null, "rate_limit_remaining_requests": null,
           "rate_limit_reset_tokens": null, "rate_limit_reset_requests": null,
           "last_used_at": null}]}
```

This is the raw rate-limit state per key — the most direct way to watch the sweeper NULL
out an exhausted key, or to confirm the header parsing is picking up what you expect.
