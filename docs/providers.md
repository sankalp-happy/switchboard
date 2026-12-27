# Providers

Three providers are built in: Groq, Google, and Anthropic. Any other OpenAI-compatible service can
be added at runtime and is served by `CustomProvider`. Each adapter connects SwitchBoard's unified
schema to one HTTP API.

There are **no vendor SDKs** in the dependency list. Every adapter talks to its upstream
over raw `httpx`, because everything but Anthropic exposes an OpenAI-compatible REST endpoint and
Anthropic's differences are small enough to handle by hand. (`google-genai` is a dependency,
but it is used only by the semantic cache for embeddings, not by any completion adapter.)

## The interface

`providers/base.py`:

```python
class LLMProvider(ABC):
    async def generate(self, request: ChatCompletionRequest) -> ProviderResult: ...
    def stream(self, request: ChatCompletionRequest) -> AsyncIterator[dict]: ...
    async def health_check(self) -> bool: ...
    async def get_cost_per_token(self) -> Dict[str, float]: ...
```

Only `generate` and `stream` are actually called. `health_check` and `get_cost_per_token` are implemented
by every adapter but invoked by nothing — no route, no router path, no metric. Treat
them as reserved surface: `get_cost_per_token` in particular returns rough hardcoded
estimates for Groq (and zeros for the rest) that no code depends on and nobody has verified.

Every adapter takes `api_key` as a constructor argument, falling back to the matching
setting when it is `None`, except `CustomProvider`, which has no setting. The router always passes an explicit key from the database; the
settings fallback exists for direct instantiation.

## `ProviderResult`

`core/schemas.py`. What `generate` returns.

| Field | Type | Set by |
|---|---|---|
| `response` | `ChatCompletionResponse` | the adapter |
| `provider` | `str` | the adapter, its own name |
| `key_id` | `int` | the **router**, after the call returns |
| `latency_ms` | `float` | the adapter, wall-clock around the HTTP call |
| `rate_limit_headers` | `Dict[str, str]` | the adapter |

`rate_limit_headers` is built by one helper in `providers/base.py`: every response header whose
lowercased name starts with `x-ratelimit`, passed through verbatim for
`core/key_manager.py` to parse. Anthropic's start with `anthropic-ratelimit-`, so they are not
collected and its keys' quota is never tracked. Failover on errors still works.

## Streaming

`stream` is an async generator of OpenAI `chat.completion.chunk` dicts. An adapter only
translates events; everything the vendors have in common lives elsewhere:

- `LLMProvider._events(payload)` in `providers/base.py` sends the request, turns an HTTP error
  into `httpx.HTTPStatusError`, parses the server-sent events, and raises if one of them is an
  error.
- `Router.stream_request` handles failover, checks that every choice got a `finish_reason`,
  records metrics, and shows usage to the client only if it asked.
- `gateway/main.py` writes the events and closes everything when the client disconnects.

An adapter puts token counts in `usage` on any chunk, as soon as it knows them. The latest one
wins, so a stream that breaks is still counted for what was reported by then.

## The registry

`routing/router.py`:

```python
BUILT_IN_PROVIDERS = {
    "groq": GroqProvider,
    "google": GoogleProvider,
    "anthropic": AnthropicProvider,
}
```

A name that is not built in is looked up in the `provider_config` table on each request, and
served by `CustomProvider`, the shared OpenAI-compatible adapter with the stored URL.

Names are matched exactly and case-sensitively against `request.provider` or
`SWITCHBOARD_PROVIDER`. Custom names are stored in lowercase. An unknown name raises `ValueError` listing the valid options.

## Adapter details

| | Groq | Google | Anthropic |
|---|---|---|---|
| Endpoint | `https://api.groq.com/openai/v1/chat/completions` | `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions` | `https://api.anthropic.com/v1/messages` |
| Auth header | `Authorization: Bearer <key>` | `Authorization: Bearer <key>` | `x-api-key: <key>` |
| Extra headers | — | — | `anthropic-version: 2023-06-01` |
| Payload | request passed through | request passed through | rebuilt, see below |
| Timeout | `TIMEOUT` in `providers/base.py`, shared by every adapter | | |
| Settings fallback | `GROQ_API_KEY` | `GOOGLE_API_KEY` | `ANTHROPIC_API_KEY` |

### Groq, Google and custom providers

All are subclasses of `OpenAICompatProvider` (`providers/openai_compat.py`) and only supply
a name, a URL and a key. The payload is
`request.model_dump(exclude_unset=True, exclude={"provider"})`, so the vendor receives
exactly the fields the caller sent and never sees SwitchBoard's routing field. Unsupported
parameters are the vendor's to reject, and its error message is passed back to the caller.

The response is passed through too, including fields SwitchBoard does not know. Only values
a partial response may leave out (`id`, `created`, `usage`, a null `content`) are filled in.

Streams always ask the vendor for `stream_options.include_usage`, because per-key accounting
needs it. Groq's `x_groq` field is read as a fallback for usage and for errors.

`response.raise_for_status()` is what turns an upstream error into the
`httpx.HTTPStatusError` the router's failover loop is written around.

### Anthropic

The only adapter that genuinely translates. `_build_payload`:

| OpenAI | Anthropic |
|---|---|
| `system` and `developer` messages, anywhere | top-level `system`, in order |
| `assistant` message with `tool_calls` | `tool_use` blocks |
| `tool` messages | `tool_result` blocks, consecutive ones in a single `user` message |
| `image_url` parts | `image` blocks, `base64` for data URLs and `url` otherwise (`detail` is ignored) |
| `tools[].function.parameters` | `tools[].input_schema` |
| `tool_choice`: `auto`, `none`, `required`, a function | `auto`, `none`, `any`, `tool` |
| `parallel_tool_calls: false` | `tool_choice.disable_parallel_tool_use: true` |
| `max_completion_tokens`, `max_tokens` | `max_tokens`, or 8192 when neither is set |
| `stop` | `stop_sequences` |
| `user` | `metadata.user_id` |
| `reasoning_effort` | `output_config.effort` |
| `response_format` with a `json_schema` | `output_config.format` |
| `temperature`, `top_p` | the same, only when the caller sets them |

Any other parameter raises `UnsupportedParameterError`, which the gateway returns as a 400,
unless its value asks for nothing (`n: 1`, `frequency_penalty: 0` and so on). So do content
parts and tool types with no equivalent. Descriptive message fields such as `name` are
ignored.

The model has the last word on some parameters: Claude 4.7 and later reject `temperature`
below 1, and several current models reject a forced `tool_choice`. Those errors come back
with Anthropic's own message.

Response mapping:

| Anthropic | Unified |
|---|---|
| every `text` block, joined | `choices[0].message.content` |
| `tool_use` blocks | `choices[0].message.tool_calls` |
| `stop_reason`: `end_turn`, `stop_sequence` | `finish_reason`: `stop` |
| `max_tokens`, `model_context_window_exceeded` | `length` |
| `tool_use` | `tool_calls` |
| `refusal` | `content_filter` |
| `usage.input_tokens` plus both cache token counts | `usage.prompt_tokens` |
| `usage.output_tokens` | `usage.completion_tokens` |

**What is lost:** `thinking` blocks are not returned. A caller therefore cannot send them
back with its tool results, and Claude loses that reasoning between tool calls. `created` is
set from local wall-clock time, because Anthropic does not return a creation timestamp.

The adapter sends `anthropic-version: 2023-06-01`. The newer `2026-10-21` rejects
`temperature` and `top_p` on every model, including older ones that still accept them.

## Adding a provider

For an OpenAI-compatible vendor you need no code: use
[`POST /admin/providers`](api-reference.md#post-adminproviders). The steps below are for a
vendor with its own API format, or one worth building in.

1. **Write the adapter.** For an OpenAI-compatible vendor, subclass `OpenAICompatProvider`
   as `providers/groq_provider.py` does. Otherwise subclass `LLMProvider` and implement its
   abstract methods. In `generate`: time the call, `raise_for_status()`, map the
   response into `ChatCompletionResponse`, collect `x-ratelimit*` headers, and return a
   `ProviderResult` with `provider` set to your registry name and `latency_ms` filled in.
2. **Register it.** Add it to `BUILT_IN_PROVIDERS` in `routing/router.py`. The name you use there is
   what callers pass as `provider` in the request body.
3. **Add the setting.** A new `<VENDOR>_API_KEY` field on `Settings` in `core/config.py` if
   you want an environment fallback, plus a line in `.env.example` and the compose
   `environment:` block.
4. **Do not** add a seeding path unless you mean it. Only Groq is auto-seeded from the
   environment (`seed_from_env`); everything else is added through `POST /admin/keys`.
5. **Test it.** Follow `tests/test_chat_parameters.py`, which runs the real adapter against
   a mocked transport. Cover at minimum: successful mapping,
   the 429 failover path, and the 401 disable path.

Things that need no change: key storage, encryption, rate-limit parsing, metrics, and the
admin API all key off the provider string and work for any name you register.

### If your vendor is not OpenAI-compatible

Follow the Anthropic adapter's shape: keep the translation entirely inside the adapter, in a
`_build_payload` helper, so the unified schema stays vendor-neutral. Where the translation
is lossy, such as dropped thinking blocks, say so in a comment, because
that difference will surface as a support question later.
