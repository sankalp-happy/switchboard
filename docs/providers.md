# Providers

Groq, Google and Anthropic are built in. Any other service with an OpenAI-compatible API can be
added while the gateway runs. All calls use plain HTTP through one shared client
(`core/http.py`); there are no vendor SDKs. `google-genai` is installed only for the cache's embeddings.

| Name | Chat endpoint | Adapter |
|---|---|---|
| `groq` | `https://api.groq.com/openai/v1/chat/completions` | `GroqProvider` |
| `google` | `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions` | `GoogleProvider` |
| `anthropic` | `https://api.anthropic.com/v1/messages` | `AnthropicProvider`, `NativeAnthropicProvider` |
| your own | `<base_url>/chat/completions` | `CustomProvider` |

A provider is given 30 seconds to connect and may then be silent for up to 120 seconds. Without
streaming, an answer is silent until it is finished, so use streams for long answers.

## Custom providers

```bash
curl -X POST http://localhost:8000/admin/providers \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "openai", "base_url": "https://api.openai.com/v1"}'
```

Then add a key for it, and send `"model": "openai/<model>"`. The dashboard does the same in its
Provider keys tab, and offers presets for common services.

- The name has up to 32 letters, digits, hyphens and underscores, and is stored in lowercase.
- The URL must not contain credentials, a query string or a fragment. `/chat/completions` at the end
  is removed.
- A provider cannot be created under a name that still has keys. Otherwise old keys would be sent to
  a new URL. Deleting a custom provider deletes its keys too.
- A server that needs no key still needs an entry here. Store any text as its key.
- In Docker, `localhost` in a URL is the gateway's container, not your machine.
- Callers with a budget need a price for each model. Prices for some OpenAI models are included and
  apply to a provider named `openai`. Add others under Prices.

## OpenAI-compatible providers

Groq, Google and custom providers share `OpenAICompatProvider` in `providers/openai_compat.py`.

**Request.** The provider receives the fields the caller sent, with three differences:

- `provider` is SwitchBoard's own and is left out.
- Streams always ask for usage (`stream_options.include_usage`), because limits and costs need it.
- A provider at `https://api.openai.com/` gets `max_tokens` as `max_completion_tokens`, because
  OpenAI's reasoning models refuse the old name.

Parameters are not checked: if the provider refuses one, the caller gets the provider's error
message.

**Response.** It is passed back with all its fields. Only what is missing is filled in, such as
`id`, `created` and `usage`.

**Streams.** The provider is always asked for token counts (`stream_options.include_usage`). The
caller sees them only if it asked too.

## Anthropic

There are two ways to Anthropic:

| The caller uses | What happens |
|---|---|
| `/v1/messages` | Passed through. See [the native path](#the-native-path) |
| `/v1/chat/completions` or `/v1/responses` | Translated by `AnthropicProvider` |

### The native path

A Messages request that goes to Anthropic keeps its own JSON. Only `model` is replaced with the
target's model, and `provider` is removed. So thinking blocks, `cache_control`, documents,
Anthropic's own tools and new fields work without SwitchBoard knowing them.

- The caller's `anthropic-version` and `anthropic-beta` headers are sent on. No others are. Without a
  version, `2023-06-01` is sent.
- The answer's body is Anthropic's own. The events of a stream keep their content and order.
- Anthropic's own error object is passed back, with secrets redacted. A 401 is not, because it is
  about the gateway's key.
- `/v1/messages/count_tokens` returns Anthropic's own count.
- Tokens read from and written to Anthropic's prompt cache are logged and priced separately.
- SwitchBoard's response cache is not used, also when Anthropic is only one target of an alias.

Limits, keys, failover and the request log work as for every other request.

### Translation from Chat Completions

| OpenAI | Anthropic |
|---|---|
| `system` and `developer` messages, anywhere | `system`, in order |
| `tool_calls` of an assistant message | `tool_use` blocks |
| `tool` messages | `tool_result` blocks, consecutive ones in one `user` message |
| `image_url` parts | `image` blocks (`detail` is ignored) |
| `tools`, `tool_choice` | the same, in Anthropic's format |
| `parallel_tool_calls: false` | `tool_choice.disable_parallel_tool_use` |
| `max_completion_tokens` or `max_tokens` | `max_tokens`, or 8192 if neither is set |
| `stop` | `stop_sequences` |
| `user` | `metadata.user_id` |
| `reasoning_effort` | `output_config.effort` |
| `response_format` with a `json_schema` | `output_config.format` |
| `temperature`, `top_p` | the same |

Anything else is a 400 with type `unsupported_parameter`, unless its value asks for nothing, such as
`n: 1`. With an alias, the next target is tried instead. The model can still refuse a parameter that
was translated. The caller then gets Anthropic's message.

| Anthropic's `stop_reason` | `finish_reason` |
|---|---|
| `end_turn`, `stop_sequence` | `stop` |
| `max_tokens`, `model_context_window_exceeded` | `length` |
| `tool_use` | `tool_calls` |
| `refusal` | `content_filter` |

`prompt_tokens` includes tokens read from and written to the prompt cache.
`prompt_tokens_details` shows them as `cached_tokens` and `cache_write_tokens`.

Thinking blocks are lost in this direction. A caller cannot send them back with its tool results.
Use `/v1/messages` if that matters.

## Messages API for other providers

`gateway/messages.py` translates `/v1/messages` for every provider but Anthropic.

**Translated:** the system prompt, text, images (base64 or URL), `tool_use`, `tool_result`, tools with
an `input_schema`, `tool_choice`, `stop_sequences`, `temperature`, `top_p`, `metadata.user_id`, and
`output_config.format` with a JSON schema. Images inside a tool result move to the user message
that follows. A `user_id` over 64 characters is replaced by its hash.

**Ignored:** thinking blocks in the history, and settings that only tune the answer, such as
`thinking`, `top_k`, `cache_control` and `output_config.effort`.

**Refused with a 400:**

- other content blocks, such as documents;
- Anthropic's own tools, such as web search;
- `mcp_servers`, `container`, `thread` and `inference_geo`;
- `max_tokens: 0`.

If an alias has an Anthropic target as well, a request that cannot be translated skips the other
targets and goes to Anthropic.

A refusal from an OpenAI model arrives as normal text. In the answer, `stop_sequence` is always null, because OpenAI's format does not say which one was
hit. `count_tokens` is an estimate of about 4 characters per token.

## Responses API

`gateway/responses.py` translates `/v1/responses` for every provider, OpenAI included. It keeps
nothing: each request must carry the whole conversation in `input`, and `store` is always reported
as false.

**Translated:** `instructions`, messages with text and images, `function_call` and
`function_call_output` items, function tools, `tool_choice`, `parallel_tool_calls`, `text.format`,
`reasoning.effort`, `max_output_tokens`, `temperature`, `top_p` and `user`.

**Ignored:** `reasoning` items in `input`, and undeclared fields that only affect tuning, billing or
storage. `metadata` is returned to the caller but not sent to the provider.

**Refused with a 400:**

- `previous_response_id`, `conversation`, `background` and `prompt`, which need stored state;
- `moderation` and `top_logprobs`;
- tools of any type but `function`, such as web search;
- files and other content types, and items of other types.

The provider can refuse more. For Anthropic, `text.format` of type `json_object` is a 400.

An answer that hit its token limit has the status `incomplete`. A stream that breaks ends with
`response.failed`.

## Adding a provider in code

This is only needed for a vendor with its own API format.

1. Subclass `LLMProvider` in `providers/base.py`. `generate` returns a `ProviderResult`. `stream` yields
   OpenAI `chat.completion.chunk` dicts. Use `_events` to send a streaming request, and
   `raise_for_status()` for errors, because the router decides by the HTTP status. Raise
   `UnsupportedParameterError` for what you cannot translate.
2. Put token counts in `usage` on any chunk, as soon as they are known. The latest one wins.
3. Return quota headers with `rate_limit_headers()`.
4. Add the class to `BUILT_IN_PROVIDERS` in `routing/router.py`.
5. Test it against a mocked transport, as `tests/test_chat_parameters.py` does.

Key storage, failover, metrics and the admin API need no change. Do not add a setting for the key:
requests only use keys from the database.
