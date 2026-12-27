# API reference

The base URL is the gateway itself, `http://localhost:8000` by default. Every route needs a token
except `/health`, `/ready` and the empty `/docs` page. See [auth.md](auth.md).

## Route table

"Client" means any client token or an admin token. "Admin" means an admin token.

| Method | Path | Token | Handler |
|---|---|---|---|
| POST | `/v1/chat/completions` | client | `chat_completions` in `gateway/completions.py` |
| POST | `/v1/responses` | client | `create_response` in `gateway/responses.py` |
| POST | `/v1/messages` | client | `create_message` in `gateway/messages.py` |
| POST | `/v1/messages/count_tokens` | client | `count_tokens` in `gateway/messages.py` |
| POST | `/v1/embeddings` | client | `embeddings` in `gateway/models.py` |
| GET | `/v1/models` | client | `list_models` in `gateway/models.py` |
| GET | `/v1/models/{model_id}` | client | `get_model` in `gateway/models.py` |
| GET | `/health` | none | `health_check` in `gateway/main.py` |
| GET | `/ready` | none | `readiness_check` in `gateway/main.py` |
| GET | `/metrics` | admin | `Instrumentator` in `gateway/main.py` |
| GET | `/openapi.json` | admin | `openapi_schema` in `gateway/main.py` |
| GET | `/docs` | none | `swagger_ui` in `gateway/main.py` |
| POST | `/admin/keys` | admin | `add_key` in `gateway/admin.py` |
| GET | `/admin/keys` | admin | `list_keys` in `gateway/admin.py` |
| DELETE | `/admin/keys/{key_id}` | admin | `delete_key` in `gateway/admin.py` |
| PATCH | `/admin/keys/{key_id}` | admin | `toggle_key` in `gateway/admin.py` |
| GET | `/admin/keys/usage` | admin | `keys_usage` in `gateway/admin.py` |
| GET | `/admin/providers` | admin | `list_providers` in `gateway/admin.py` |
| POST | `/admin/providers` | admin | `create_provider` in `gateway/admin.py` |
| DELETE | `/admin/providers/{name}` | admin | `remove_provider` in `gateway/admin.py` |
| GET | `/admin/stats` | admin | `get_stats` in `gateway/admin.py` |
| POST | `/admin/alerts/test` | admin | `test_alert` in `gateway/admin.py` |
| POST | `/admin/clients` | admin | `create_client` in `gateway/admin_clients.py` |
| GET | `/admin/clients` | admin | `list_clients` in `gateway/admin_clients.py` |
| PATCH | `/admin/clients/{client_id}` | admin | `update_client` in `gateway/admin_clients.py` |
| DELETE | `/admin/clients/{client_id}` | admin | `delete_client` in `gateway/admin_clients.py` |
| GET | `/admin/routes` | admin | `list_routes` in `gateway/admin_routing.py` |
| PUT | `/admin/routes/{alias}` | admin | `put_route` in `gateway/admin_routing.py` |
| DELETE | `/admin/routes/{alias}` | admin | `delete_route` in `gateway/admin_routing.py` |
| GET | `/admin/health` | admin | `provider_health` in `gateway/admin_routing.py` |
| GET | `/admin/cache` | admin | `cache_status` in `gateway/admin_cache.py` |
| DELETE | `/admin/cache` | admin | `clear_cache` in `gateway/admin_cache.py` |
| GET | `/admin/analytics` | admin | `analytics` in `gateway/admin_analytics.py` |
| GET | `/admin/requests` | admin | `list_requests` in `gateway/admin_analytics.py` |
| GET | `/admin/prices` | admin | `list_prices` in `gateway/admin_analytics.py` |
| PUT | `/admin/prices` | admin | `put_price` in `gateway/admin_analytics.py` |
| DELETE | `/admin/prices` | admin | `delete_price` in `gateway/admin_analytics.py` |

There is no `/redoc`: ReDoc has no clean way to attach a token when it fetches the schema.

---

## Rules shared by the /v1 endpoints

### Authentication

Send `Authorization: Bearer <token>`. If that header is absent, `x-api-key: <token>` works too,
on every `/v1` route. It is what the Anthropic SDKs send.

### Choosing a model

`Router.prepare` in `routing/router.py` decides which provider and model a request means:

1. If the body has `provider`, that provider gets `model` exactly as written.
2. Otherwise, if `model` is an alias from [`/admin/routes`](#routes-and-provider-health), its
   targets are used.
3. Otherwise, if `model` starts with the name of a known provider and a slash, as in
   `groq/openai/gpt-oss-120b`, the first part is the provider and the rest is the model.
4. Otherwise the provider is `SWITCHBOARD_PROVIDER`.

`provider` is SwitchBoard's own field. It is never sent on. `model` may have at most 200 characters.

### Request headers

| Header | Endpoints | Effect |
|---|---|---|
| `X-Request-ID` | all that write a request log row | Used as the request's id if it has 1 to 64 letters, digits, `.`, `_` or `-`. Otherwise a new id is made |
| `Cache-Control: no-cache` | chat, responses, messages | Do not look in the cache, but store the answer |
| `Cache-Control: no-store` | chat, responses, messages | Neither look in the cache nor store the answer |
| `anthropic-version`, `anthropic-beta` | messages, count_tokens | Passed on when the target is Anthropic |

### Response headers

These apply to `/v1/chat/completions`, `/v1/responses` and `/v1/messages`. Embeddings send only
`X-Provider` and `X-Request-ID`.

| Header | When | Meaning |
|---|---|---|
| `X-Request-ID` | always, also on errors that happen after the body was accepted | The id in the request log |
| `X-Cache` | every answer | `HIT`, `MISS`, or `BYPASS` if the cache was not asked or could not answer |
| `X-Cache-Type` | cache hits | `exact` or `semantic` |
| `X-Semantic-Similarity` | semantic hits, and misses where a comparison ran | Similarity of the closest cached question, 4 decimal places |
| `X-Provider` | not on cache hits | The provider that answered |
| `X-Latency-Ms` | not on cache hits or streams | How long the provider took, 1 decimal place |

A request bypasses the cache if it uses tools or content parts, if it sends one of the
`Cache-Control` values above, if `CACHE_TTL_SECONDS` is 0, or if Redis is down. See
[caching.md](caching.md).

### Status codes

| Code | When |
|---|---|
| 400 | Unknown provider. A field the target cannot take. `models`, `route`, `service_tier` or `speed` with a [limited token](auth.md#limits-and-budgets). A 400 from the provider |
| 401 | No token, or a malformed `Authorization` header |
| 403 | The token is unknown, disabled or expired. Or `model_not_allowed` or `model_not_priced`, see [auth.md](auth.md#limits-and-budgets) |
| 402, 403, 404, 413 | From the provider, if no other target could answer |
| 413 | The body is larger than 32 MB |
| 422 | The body does not match the schema. `/v1/messages` and `/v1/responses` answer 400 instead. Also a 422 from the provider |
| 429 | A limit of the token (`rate_limit_exceeded`), its budget (`insufficient_quota`), or every key of the provider is rate limited |
| 502 | The provider failed or could not be reached, with every key and target |
| 503 | No usable key for the provider, or the database could not check the token |

A provider's 401 is never passed on, because it is about the gateway's key and not the caller's
token. It counts as a failed attempt and ends as a 502. If several targets fail, the most useful
error is returned: a 429 with the shortest wait first, then another 4xx, then the rest
(`Router._most_useful`).

### Error shape

Errors from the gateway's pipeline and from providers use OpenAI's shape:

```json
{"error": {"message": "This token may not use the model 'x'.", "type": "invalid_request_error",
           "param": "model", "code": "model_not_allowed"}}
```

`param` and `code` are present only when they are known. A provider's own error fields are kept.
Provider keys and upstream URLs are removed from messages.

On `/v1/chat/completions`, `/v1/embeddings` and `/v1/models`, errors from the token check and from
body validation have FastAPI's shape instead: `{"detail": ...}`. `/v1/messages` and
`/v1/responses` render every error in their own format. The 413 for a body with a
`Content-Length` over 32 MB has the OpenAI shape on every route.

---

## POST /v1/chat/completions

OpenAI's Chat Completions API.

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "groq/openai/gpt-oss-20b", "messages": [{"role": "user", "content": "Hi"}]}'
```

### Request: `ChatCompletionRequest` in `core/schemas.py`

| Field | Type | Default | Notes |
|---|---|---|---|
| `model` | string | required | An alias, `provider/model`, or a model name |
| `messages` | list | required | Each has `role`, `content` (string, list of content parts, or null), and optionally `tool_calls` and `tool_call_id` |
| `provider` | string | unset | See [Choosing a model](#choosing-a-model) |
| `temperature` | number | unset | Unset means the provider's default |
| `max_tokens`, `max_completion_tokens` | integer | unset | Anthropic needs a limit, so it gets 8192 when both are unset |
| `n` | integer | unset | 1 to 128. Anthropic accepts only 1 |
| `tools`, `tool_choice`, `parallel_tool_calls` | | unset | OpenAI's shape for every provider |
| `stream` | boolean | `false` | See [Streaming](#streaming) |
| `stream_options` | object | unset | `{"include_usage": true}` adds a last chunk with the token counts |
| anything else | | | Kept and passed on. Never silently dropped |

Groq, Google and custom providers get every field as sent and refuse what they do not support.
Requests to Anthropic are translated, and a field without an equivalent is refused with 400 and
type `unsupported_parameter`, unless an alias has another target that takes it. See
[providers.md](providers.md).

### Response

```json
{
  "id": "chatcmpl-...",
  "object": "chat.completion",
  "created": 1756000000,
  "model": "openai/gpt-oss-20b",
  "choices": [
    {"index": 0, "message": {"role": "assistant", "content": "..."}, "finish_reason": "stop"}
  ],
  "usage": {"prompt_tokens": 9, "completion_tokens": 12, "total_tokens": 21}
}
```

When the model calls tools, `message.tool_calls` is present, `content` may be `null`, and
`finish_reason` is `tool_calls`. Extra fields from the provider are passed through. For Anthropic,
`usage.prompt_tokens_details` holds `cached_tokens` and `cache_write_tokens` if there were any.

### Streaming

`stream: true` returns `text/event-stream` with OpenAI chunks, for every provider:

```
data: {"id": "...", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": null}], ...}

data: {"id": "...", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], ...}

data: [DONE]
```

**`[DONE]` means the answer is complete.** Before the first chunk, other keys and targets are
tried, and a failure of all of them is an ordinary HTTP error. After the first chunk the status can
no longer change, so the stream ends with an error event and no `[DONE]`:

```
data: {"error": {"message": "The provider's stream failed before it finished: ...", "type": "upstream_error"}}
```

This covers dropped connections, errors the provider sends inside the stream, 120 seconds of
silence, and a stream that ends without a `finish_reason`. The gateway does not retry then, because
the client already holds part of an answer.

Finished plain-text streams are stored in the cache. A cached answer is replayed as a stream when
the request asks for one. When the client disconnects, the request to the provider is closed.

---

## POST /v1/responses

OpenAI's Responses API, translated for every provider. It is stateless: nothing is stored, so each
request must carry the whole conversation in `input`.

```bash
curl http://localhost:8000/v1/responses \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "groq/openai/gpt-oss-20b", "instructions": "Be brief.", "input": "Hi"}'
```

### Request: `ResponsesRequest` in `gateway/responses.py`

| Field | Type | Default | Notes |
|---|---|---|---|
| `model` | string | required | As on chat completions |
| `input` | string or list | required | Items of type `message`, `function_call` and `function_call_output`. `reasoning` items are skipped. Other types are refused |
| `instructions` | string | unset | Becomes the first system message |
| `tools` | list | unset | Only type `function`. Hosted tools such as web search are refused |
| `tool_choice` | string or object | unset | `auto`, `none`, `required`, or one function |
| `parallel_tool_calls` | boolean | unset | Sent on only together with `tools` |
| `text` | object | unset | `text.format` may be `text`, `json_object` or `json_schema` |
| `reasoning` | object | unset | Only `effort` is used |
| `max_output_tokens` | integer | unset | At least 1 |
| `temperature`, `top_p`, `user` | | unset | Passed on |
| `metadata` | object | unset | Returned in the response, not sent to the provider |
| `stream` | boolean | `false` | |
| `provider` | string | unset | As on chat completions |

Message content may hold `input_text`, `output_text`, `refusal`, and `input_image` with an
`image_url`. An image given as `file_id` is refused.

`previous_response_id`, `conversation`, `background`, `prompt`, `moderation` and `top_logprobs` are
refused with 400, because ignoring them would change what was asked for. Any other field is
ignored.

### Response

```json
{
  "id": "resp_...", "object": "response", "status": "completed", "model": "openai/gpt-oss-20b",
  "output": [{"id": "msg_...", "type": "message", "status": "completed", "role": "assistant",
              "content": [{"type": "output_text", "text": "Hello.", "annotations": [], "logprobs": []}]}],
  "usage": {"input_tokens": 14, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": 3, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 17}
}
```

The request's settings are repeated in the response and left out above. `store` is always `false`.
Tool calls are items of type `function_call`. If the model stopped early, `status` is `incomplete`
and `incomplete_details.reason` is `max_output_tokens` or `content_filter`.

A stream has OpenAI's named events, from `response.created` to `response.completed` or
`response.incomplete`. A failure after the first event ends the stream with `response.failed`.
There is no `[DONE]`.

---

## POST /v1/messages

Anthropic's Messages API. It works with every provider.

```bash
curl http://localhost:8000/v1/messages \
  -H "x-api-key: $TOKEN" -H "anthropic-version: 2023-06-01" -H "Content-Type: application/json" \
  -d '{"model": "anthropic/claude-sonnet-5-6", "max_tokens": 200,
       "messages": [{"role": "user", "content": "Hi"}]}'
```

**If the target is Anthropic**, the body is sent as the caller wrote it, except for `model` and
`provider`. The answer comes back unchanged. Thinking blocks, `cache_control` and server tools
therefore work. Of the caller's headers, only `anthropic-version` and `anthropic-beta` are sent on.
These answers are never cached. An alias with an Anthropic target bypasses the cache on this
endpoint, whichever target answers.

**For every other provider**, the request is translated to a chat completion and the answer is
translated back.

### Request: `MessagesRequest` in `gateway/messages.py`

| Field | Type | Default | Notes for providers other than Anthropic |
|---|---|---|---|
| `model` | string | required | As on chat completions |
| `messages` | list | required | At least one. Text, base64 or URL images, `tool_use` and `tool_result` blocks. Thinking blocks are left out. Other blocks are refused |
| `max_tokens` | integer | required | At least 1. Anthropic also accepts 0, which only fills its prompt cache |
| `system` | string or list | unset | Text blocks |
| `tools`, `tool_choice` | | unset | Only tools with an `input_schema`. Anthropic's server tools are refused |
| `stop_sequences`, `temperature`, `top_p` | | unset | Passed on |
| `metadata` | object | unset | `user_id` becomes `user`. It is hashed if it is longer than 64 characters |
| `output_config` | object | unset | `format` of type `json_schema` is used, the rest is ignored |
| `stream` | boolean | `false` | |
| `provider` | string | unset | As on chat completions |
| anything else | | | Ignored, except `mcp_servers`, `container`, `thread` and `inference_geo`, which are refused |

### Response

```json
{
  "id": "msg_...", "type": "message", "role": "assistant", "model": "claude-sonnet-5-6",
  "content": [{"type": "text", "text": "Hello."}],
  "stop_reason": "end_turn", "stop_sequence": null,
  "usage": {"input_tokens": 8, "output_tokens": 4,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
}
```

Streams have Anthropic's events, from `message_start` to `message_stop`. A failure after the first
event is sent as an `error` event, and `message_stop` never follows it.

Every error has Anthropic's shape, and the id is also in the `request-id` header:

```json
{"type": "error", "error": {"type": "rate_limit_error", "message": "..."}, "request_id": "..."}
```

An error that Anthropic itself sent keeps its type and message, except for a 401. A body that does
not match the schema gets 400, not 422.

## POST /v1/messages/count_tokens

Takes the same body as `/v1/messages`, without the need for `max_tokens`, and returns
`{"input_tokens": 42}`.

```bash
curl http://localhost:8000/v1/messages/count_tokens \
  -H "x-api-key: $TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "anthropic/claude-sonnet-5-6", "messages": [{"role": "user", "content": "Hi"}]}'
```

If the model belongs to Anthropic and the token may use it, this is Anthropic's own count.
Otherwise it is an estimate of 4 characters per token, too low for code and for non-Latin text. The
estimate is also used for aliases, when Anthropic does not answer within 10 seconds, and when it
answers with an error. Counting is not in the request log and does not use up any limit.

---

## POST /v1/embeddings

OpenAI's Embeddings API. The body is sent to the provider's `/embeddings` endpoint, and the answer
is returned unchanged.

```bash
curl http://localhost:8000/v1/embeddings \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "google/gemini-embedding-001", "input": "a sentence"}'
```

| Field | Type | Default | Notes |
|---|---|---|---|
| `model` | string | required | A concrete model. An alias gets 400, because vectors from different models cannot be compared |
| `input` | string or list | required | |
| `provider` | string | unset | As on chat completions. `anthropic` gets 400, because it has no embeddings API |
| anything else | | | Passed on |

```json
{"object": "list", "model": "...", "data": [{"object": "embedding", "index": 0, "embedding": [0.01, -0.02]}],
 "usage": {"prompt_tokens": 3, "total_tokens": 3}}
```

Other keys of the same provider are tried if one fails. A key that gets a 401 here is not disabled,
because it may only lack permission for embeddings. Embeddings are never cached.

---

## GET /v1/models

```bash
curl http://localhost:8000/v1/models -H "Authorization: Bearer $TOKEN"
```

```json
{"object": "list", "data": [
  {"id": "fast", "object": "model", "created": 0, "owned_by": "switchboard"},
  {"id": "groq/openai/gpt-oss-20b", "object": "model", "created": 1754407957, "owned_by": "groq"}]}
```

Lists every alias, then the models of each provider that has an enabled key, as `provider/model`.
A token with `allowed_models` sees only the models it may use. Each provider's list is kept for 10
minutes. A provider that does not answer within 5 seconds is shown with its last known list, or
left out, and asked again after 60 seconds.

## GET /v1/models/{model_id}

Returns one entry of that list. The id may contain slashes. An id that is not in the list gets 404
with code `model_not_found`.

```bash
curl http://localhost:8000/v1/models/groq/openai/gpt-oss-20b -H "Authorization: Bearer $TOKEN"
```

---

## Operations

### GET /health

Tells whether the process is running. It always answers 200, so that a missing cache does not fail
a healthcheck.

```json
{"status": "ok", "version": "...", "cache": "ok"}
```

`version` is read from the `VERSION` file. `cache` is `ok` or `unavailable`, from a ping to Redis on
each call. After a failure Redis is not asked again for 5 seconds.

### GET /ready

`{"status": "ok"}` if the database answers. Otherwise 503 and `{"status": "unavailable"}`, with the
reason in the log. Redis does not count, because the gateway works without it. The container's
healthcheck uses this route.

### GET /metrics

Prometheus text format. See [observability.md](observability.md).

### GET /openapi.json and GET /docs

`/openapi.json` is the schema of every route, so it needs an admin token. `/docs` is a static
Swagger page without any data. It asks for an admin token in the browser, keeps it in
`localStorage` as `switchboard_admin_token`, and sends it when it loads the schema.

---

## Admin API

Each admin router has `Depends(require_admin)` on the router itself, so the check travels with the
routes. A missing or malformed token gets 401 and any other token 403. A body or parameter that
does not match the schema gets 422. Errors have the shape `{"detail": ...}`.

### Provider keys

**POST `/admin/keys`** stores a key.

```json
{"provider": "groq", "api_key": "gsk_...", "label": "personal"}
```

`label` defaults to `""`. Returns `{"id": 3, "message": "Key added successfully"}`. 400 if the
provider is unknown. 500 if `ENCRYPTION_KEY` is missing or not a valid Fernet key.

**GET `/admin/keys`** lists keys. `?provider=groq` filters. Every column of `api_keys` is
returned except the key itself. `api_key_masked` holds its first and last 4 characters, or `****`
if it has 10 characters or fewer or cannot be decrypted.

```json
{"keys": [{"id": 1, "provider": "groq", "label": "env-default", "is_enabled": 1,
           "rate_limit_remaining_tokens": null, "rate_limit_remaining_requests": null,
           "rate_limit_reset_tokens": null, "rate_limit_reset_requests": null,
           "rate_limit_resets_at": null, "last_used_at": null, "created_at": "...",
           "api_key_masked": "gsk_...aB2c"}]}
```

**PATCH `/admin/keys/{key_id}`** takes `{"is_enabled": false}` and returns
`{"message": "Key disabled"}`. The router disables a key in the same way when a provider answers
401. 404 if there is no such key.

**DELETE `/admin/keys/{key_id}`** returns `{"message": "Key deleted"}`, or 404. The key's minute
counts are deleted too. Its rows in the request log stay.

**GET `/admin/keys/usage`** counts requests and tokens per key. Keys without traffic are listed
with zeros. Counts are kept per minute, so `last_1m` covers between one and two minutes.

```json
{"keys": [{"id": 1, "label": "env-default", "provider": "groq",
           "last_24h": {"request_count": 42, "total_tokens": 91234},
           "last_1m":  {"request_count": 2,  "total_tokens": 3120}}]}
```

**GET `/admin/stats`** returns `total_keys`, `active_keys`, and the quota state of each key: the
fields of `/admin/keys` without `created_at` and `rate_limit_resets_at`, with `is_enabled` as a
boolean.

### Providers

**GET `/admin/providers`** lists built-in and added providers. `base_url` is `null` for built-in
ones. `keys_with_quota` counts keys whose remaining tokens are unknown or above 100, disabled keys
included.

```json
{"providers": [{"provider": "groq", "base_url": null,
                "total_keys": 3, "enabled_keys": 2, "keys_with_quota": 1}]}
```

**POST `/admin/providers`** adds an OpenAI-compatible provider and returns what was stored.

```json
{"name": "mistral", "base_url": "https://api.mistral.ai/v1"}
```

- `name`: 1 to 32 letters, digits, `-` or `_`, starting with a letter or digit. Stored in lowercase.
- `base_url`: `http` or `https`, without credentials, query string or fragment. A slash or
  `/chat/completions` at the end is dropped. Private addresses are allowed, because local model
  servers are a main use.

409 if the name is taken, or if keys are still stored under it. A URL cannot be changed later. So a
stored key is never sent to an address that was not there when the key was added.

**DELETE `/admin/providers/{name}`** deletes an added provider with its keys. Returns
`{"message": "Provider and its keys deleted"}`, or 404. Built-in providers cannot be deleted.

### Client tokens

What the limits mean is described in [auth.md](auth.md#limits-and-budgets).

**POST `/admin/clients`** creates a token and answers 201. Only `name` is required.

| Field | Type | Default | Valid values |
|---|---|---|---|
| `name` | string | required | 1 to 64 characters |
| `rpm_limit` | integer | `null` | Requests per minute, 1 to 10^12. `null` = no limit |
| `tpm_limit` | integer | `null` | Tokens per minute, 1 to 10^12. `null` = no limit |
| `budget_usd` | number | `null` | Above 0. `null` = no budget |
| `budget_period` | string | `month` | `day` or `month` |
| `allowed_models` | list | `null` | At most 200 patterns of 1 to 256 characters. `null` or empty = all models |
| `expires_at` | string | `null` | A time with a UTC offset. `null` = never |

A field that is not in the table gets 422, so a misspelt limit cannot create a token without it.

```json
{"id": 1, "name": "support-bot", "token_prefix": "sb-Ab3xY", "is_enabled": true,
 "rpm_limit": 60, "tpm_limit": null, "budget_usd": 25.0, "budget_period": "month",
 "allowed_models": ["fast", "groq/*"], "expires_at": null, "created_at": "2026-12-28T10:00:00.000Z",
 "last_used_at": null, "spent_usd": 0.0, "token": "sb-..."}
```

**`token` is shown only in this response.** `spent_usd` is what the token has cost in its current
budget period.

**GET `/admin/clients`** returns `{"clients": [...]}` in the same form, without `token`.

**PATCH `/admin/clients/{client_id}`** takes any of the fields above and `is_enabled`. Fields that
are absent stay as they are. `null` clears a limit, but is refused for `name`, `budget_period` and
`is_enabled`. Returns the client, or 404. The change applies from the next request on.

**DELETE `/admin/clients/{client_id}`** returns `{"message": "Client deleted"}`, or 404. The token
stops working at once. Its rows in the request log stay.

### Routes and provider health

How targets are tried is described in [routing-and-keys.md](routing-and-keys.md).

**GET `/admin/routes`** returns `{"routes": [{"alias", "strategy", "targets"}]}`.

**PUT `/admin/routes/{alias}`** creates or replaces an alias and returns it.

```json
{"strategy": "priority",
 "targets": [{"provider": "groq", "model": "openai/gpt-oss-120b"},
             {"provider": "google", "model": "gemini-4-neon", "weight": 1}]}
```

- `alias`: 1 to 64 letters, digits, `.`, `_` or `-`, starting with a letter or digit.
- `strategy`: `priority` (the default) or `weighted`.
- `targets`: 1 to 10. `weight` is 1 to 1000, defaults to 1, and matters only for `weighted`.

400 if a target's provider is unknown.

**DELETE `/admin/routes/{alias}`** returns `{"message": "Route deleted"}`, or 404.

**GET `/admin/health`** shows the circuit breaker of every provider, as this process sees it.
`state` is `closed`, `open` or `half_open`.

```json
{"providers": [{"provider": "groq", "state": "open", "consecutive_failures": 5, "retry_in_seconds": 21.4}]}
```

### Cache

**GET `/admin/cache`** always answers 200. `status` is `ok` or `unavailable`.
`semantic_enabled` is false without a `GOOGLE_API_KEY`.

```json
{"status": "ok", "entries": 128, "ttl_seconds": 3600, "similarity_threshold": 0.9, "semantic_enabled": true}
```

**DELETE `/admin/cache`** deletes every cached answer, for all callers, and returns
`{"deleted": 128}`. 503 if Redis is down.

### Analytics, requests and prices

What the numbers mean is described in [observability.md](observability.md).

**GET `/admin/analytics`** takes `hours`, 1 to 2160, default 24.

| Field | Content |
|---|---|
| `hours`, `bucket` | The period, and the size of a step in `series`: `minute` up to 2 hours, `hour` up to 72, `day` above that |
| `totals` | `requests`, `errors`, `rejected`, `cache_hits`, `prompt_tokens`, `cached_tokens`, `completion_tokens`, `cost_usd`, `saved_usd`, `unpriced_requests`, `latency_p50_ms`, `latency_p95_ms` |
| `series` | One entry per step, without gaps: `bucket`, `requests`, `errors`, `cache_hits`, `tokens`, `cost_usd` |
| `by_model`, `by_provider`, `by_client` | The 20 with the most requests: `name`, `requests`, `errors`, `tokens`, `cost_usd` |

**GET `/admin/requests`** returns the request log, newest first, as
`{"requests": [...], "next_before_id": 812}`. A row has every column of
[`request_log`](data-model.md#request_log).

| Parameter | Default | Meaning |
|---|---|---|
| `limit` | 50 | 1 to 500 |
| `before_id` | unset | For the next page, pass `next_before_id`. It is `null` on the last page |
| `status` | all | `success`, `error`, `cancelled` or `rejected` |
| `provider` | all | Exact name |
| `model` | all | Exact name, either as requested or as sent to the provider |
| `client` | all | Exact caller name |

**GET `/admin/prices`** returns `{"prices": [...]}`, sorted by provider and model. All prices are
USD per million tokens.

**PUT `/admin/prices`** adds or replaces one price and returns it. It applies to new requests only.

```json
{"provider": "anthropic", "model": "claude-sonnet-5-6", "input_per_mtok": 2, "output_per_mtok": 10,
 "cached_input_per_mtok": 0.1, "cache_write_per_mtok": 2.5}
```

Prices are 0 to 1,000,000. The last two are optional. If they are `null` or absent, tokens read from
or written to the provider's prompt cache cost as much as other input. The provider does not have
to exist.

**DELETE `/admin/prices?provider=groq&model=...`** returns `{"message": "Price deleted"}`, or 404.

### Alerts

**POST `/admin/alerts/test`** posts a test message to `ALERT_WEBHOOK_URL` and returns
`{"message": "The webhook accepted the test message"}`. 400 if the setting is empty. 502 if the
webhook refused the message or could not be reached.
