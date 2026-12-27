# Response cache

The cache keeps finished text answers in Redis and gives them to the same caller again. It is
in `cache/redis_client.py`; `gateway/completions.py` decides when to use it.

There are two tiers:

| Tier | Matches | Needs |
|---|---|---|
| Exact | The identical request | Redis |
| Semantic | The same request with a differently worded last message | Redis and `GOOGLE_API_KEY` |

The exact tier is on by default, **also without a Google key**. An identical request then gets the
identical answer until it expires, whatever its `temperature`. Set `CACHE_TTL_SECONDS=0` if you
do not want that.

## What must be equal

An answer is only reused if all of these are the same:

- **The caller.** Each client token has its own entries. So does each token in `CLIENT_TOKENS` and
  `ADMIN_TOKENS`. No caller can receive an answer that was made for another.
- **The model and provider**, after `provider/model` names and the default provider are resolved.
- **The alias and its targets**, if an alias was used. Editing an alias retires its old answers.
- **Every parameter the caller set**, whether SwitchBoard knows it or not. Only `stream` and
  `stream_options` do not count. A parameter sent as `null` counts as left out.
- **The messages.** All of them for the exact tier. All but the last for the semantic tier.

The semantic tier also requires:

- The last message has the role `user` and is not empty.
- The numbers in it are the same, in the same order. "17 * 23" and "17 * 24" have almost the same
  embedding, so similarity alone would mix them up.
- Its similarity to an earlier question is at least `CACHE_SIMILARITY_THRESHOLD`.

The three chat endpoints share entries when they lead to the same internal request.

## Requests that bypass the cache

- Requests with `tools` or `functions`, or with a tool call or tool result in the messages.
- Requests in which any message's content is not plain text, such as an image. `/v1/messages` and
  `/v1/responses` turn a list of text blocks into plain text first, so those can be cached.
- `/v1/messages` when Anthropic is the provider or one of the alias's targets.
- `POST /v1/embeddings`.
- Everything, if `CACHE_TTL_SECONDS` is 0.

A caller can also decide this per request, with the `Cache-Control` request header:

| Header | Lookup | Store |
|---|---|---|
| `Cache-Control: no-cache` | no | yes, replacing the old answer |
| `Cache-Control: no-store` | no | no |

## What is stored

Only an answer in which every choice ended with `finish_reason: "stop"` and has no tool calls.
Answers that were cut off, filtered or failed are never stored.

**Streams** are stored as well, once the last chunk was delivered, if they had one choice of plain
text. A stream that carried anything else, such as reasoning text or logprobs, is not stored,
because it could not be put together again faithfully. A cached answer can serve a stream and a
normal request alike. To a stream it is sent as a few chunks, without the original timing.

## Response headers

| Header | Value |
|---|---|
| `X-Cache` | `HIT`, `MISS`, or `BYPASS` if the cache was not asked. `BYPASS` includes `no-cache` and an unreachable Redis |
| `X-Cache-Type` | `exact` or `semantic`, on a hit |
| `X-Semantic-Similarity` | The best similarity found. On a semantic hit, and on a miss if there was something to compare with |

A hit has no `X-Provider`. In the request log it costs 0, and `saved_usd` holds what the answer
would have cost if a price is known. A hit still counts as a request towards the caller's
requests per minute, but its tokens do not count.

## How a lookup works

1. `slot()` hashes the caller, scope and messages. It returns nothing if the request must bypass
   the cache.
2. One `GET` on `switchboard:cache:entry:<hash>` finds an identical request. Nothing is sent to
   Google for it.
3. Otherwise the last message is embedded with `gemini-embedding-001`, in 768 dimensions.
4. `switchboard:cache:index:<hash>` is read. It is a sorted set of the questions asked in this one
   context: same caller, scope, earlier messages and numbers. Each has its vector.
5. The most similar question at or above the threshold gives the answer.

The vector is kept for storing the answer, so a miss needs one embedding, not two. An index holds
the 256 newest questions. The lookup never scans Redis.

## When something fails

The cache never fails a request.

| Failure | What happens |
|---|---|
| Redis is unreachable | An error is logged, and requests go on with `X-Cache: BYPASS`. Redis is left alone for 5 seconds, so not every request waits for a timeout (0.5 s to connect, 1 s to answer) |
| Google does not answer within 5 seconds | The semantic tier pauses for 30 seconds. Exact matches still work |
| Google returns an error | This request is treated as a miss, and the answer is stored for exact matches only |
| An entry cannot be read | It is ignored with a warning |
| Redis evicted an entry early | It is a miss, and the question is removed from its index |

`/health` and `GET /admin/cache` show whether Redis is reachable.

## Tuning

| Setting | Default | Effect |
|---|---|---|
| `CACHE_TTL_SECONDS` | `3600` | How long an answer is kept. `0` turns the cache off |
| `CACHE_SIMILARITY_THRESHOLD` | `0.9` | How alike two questions must be, from 0 to 1 |
| `GOOGLE_API_KEY` | empty | Turns the semantic tier on |

A lower threshold gives more hits and more wrong ones. A wrong hit is silent: the caller gets a
plausible answer to another question. The default was not measured against live embeddings of the
current format, so check it with your own prompts. The `X-Semantic-Similarity` header on misses
shows how close they came. To keep exact matches only, leave `GOOGLE_API_KEY` empty.

A new value applies after a restart. Entries stored earlier keep their old lifetime.

Docker Compose limits Redis to 512 MB and drops the least recently used entries beyond that.

## Clearing

```bash
curl -X DELETE http://localhost:8000/admin/cache -H "Authorization: Bearer $ADMIN_TOKEN"
```

This deletes every answer, for all callers, and returns how many there were. It is 503 if Redis is
down. Other data in the same Redis is not touched. To replace one answer, repeat that request with
`Cache-Control: no-cache`.

## Privacy

With `GOOGLE_API_KEY` set, the last user message of a cacheable request is sent to Google whenever
there is no exact match, whichever provider answers the request. Earlier messages and the answer
are not sent. A request with `Cache-Control: no-store` sends nothing to Google for the cache.

Answers are stored in Redis unencrypted, together with the vectors of questions. The questions
themselves are stored only as hashes. Compose protects Redis with a password and does not publish
its port.
