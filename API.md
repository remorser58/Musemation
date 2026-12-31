# Muse2api API

Muse2api is the optional text API mode of Musemation. After [setup](OPERATIONS.md), run `python muse2api.py serve` on Windows or `python3 muse2api.py serve` on macOS and Linux. The original `server.py serve` keeps its original routes and model IDs. The owner API listens only on loopback and requires the private owner bearer key.

## Client connection

With the default port, use base URL `http://127.0.0.1:8089/v1` and model `muse2api`. The original `musemation` model ID remains accepted. Responses identify the canonical `musemation` model; aliases never change the provider.

```python
from pathlib import Path
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8089/v1",
    api_key=(Path.home() / ".musemation" / "owner.key").read_text().strip(),
    timeout=660,
    max_retries=0,
)
answer = client.chat.completions.create(
    model="muse2api",
    messages=[{"role": "user", "content": "Summarize this argument: ..."}],
)
print(answer.choices[0].message.content)

response = client.responses.create(
    model="muse2api",
    input="Explain this result: ...",
    instructions="Answer in Korean.",
    background=True,
    metadata={"purpose": "review"},
)
print(response.id, response.status)
response = client.responses.retrieve(response.id)
# To cancel an unfinished background response:
# response = client.responses.cancel(response.id)
```

The OpenAI Python package is a **client dependency only**. The gateway uses the Python 3.10+ standard library. Browser mode also uses Node.js 22+ and an installed browser. Connector mode works without a local browser driver. Neither mode uses a provider developer API key.

## Endpoints and input

| Method | Path | Contract |
| --- | --- | --- |
| GET | `/v1/models` | Product alias and original model |
| GET | `/v1/models/{model}` | One known model; unknown IDs return 404 |
| GET | `/v1/health` | Authenticated process health; no model request |
| GET | `/v1/readiness` | 200 if a turn can be attempted, otherwise 503 with a reason |
| GET | `/v1/capabilities` | Limits, actual transport binding, supported API features |
| POST | `/v1/chat/completions` | Existing text transcript API; product alias accepted |
| POST | `/v1/responses` | Text input or a full text transcript; optional instructions |
| GET | `/v1/responses/{response_id}` | Durable status and completed output |
| POST | `/v1/responses/{response_id}/cancel` | Only responses created with `background=true`; empty body accepted |

Responses supports `model`, `input`, `instructions`, `stream`, `background`, `metadata`, `store=true` and `text.format.type=text`. Supply a full transcript when history is needed. Unsupported fields and modalities are rejected before a job is created. Tools, image/audio input, JSON-schema output, implicit response chaining and `store=false` are not implemented. Sampling and token-budget controls are not passed through to a web UI. Token usage is `null`; no counts are invented.

Text input is limited to 32 KiB of UTF-8 across the canonical transcript. The provider envelope separately allows 48 KiB, including assignment instructions. Completed output is subject to the existing ledger limit advertised by capabilities. A text input item can use `input_text`; assistant history can use `output_text`.

## Completion, streaming and cancellation

A background request returns a stored response ID immediately. Poll retrieval until its status is `completed`, `failed` or `cancelled`.

In 2api mode, a synchronous Chat Completions or Responses request still pending after `--chat-wait` returns HTTP 504 (`still_running`), even with an explicit `Idempotency-Key`. Use `Location` to poll or repeat the same request with the same key to get the answer. The original `server.py serve` mode keeps returning HTTP 202 and the job for pending keyed, non-streaming chats.

Both APIs buffer the whole answer. SSE keeps the connection alive with comment lines while waiting and then emits a completed answer. Responses uses typed events with monotonically increasing `sequence_number`, output item/content events, one text delta and `response.completed`. It never labels partial or unconfirmed text as a completed answer. A stream failure uses a typed `error` event; consumers must handle that event because the SDK can yield it without raising an exception. Streaming replay with `starting_after` is unsupported.

Cancellation prevents the local result from becoming a successful completion and signals the browser driver to stop. A request already sent may still consume provider usage; cancellation is not a provider refund or a guaranteed remote stop. An uncertain delivery holds dispatch until the owner checks the original conversation and explicitly resumes. No automatic retry or provider fallback occurs.

## Request identity

An explicit `Idempotency-Key` is recommended for application-level retries. Reusing the key with a different canonical request returns 409. Without the header, identical requests share a durable automatically generated key and the existing replay/failure windows. Do not create a new key merely because a request timed out.

Responses settings and their association with the underlying job are stored in an additive SQLite table. A response ID can only retrieve a job created through Responses. Background mode, instructions and metadata are immutable for a given request identity. Old jobs, keys and schema versions remain readable.

The optional `X-Muse-Transport` header must match the currently advertised transport, including the browser profile binding. A mismatch returns 409 before submission.

## Readiness and account boundaries

`ready=true` means the current transport appears able to attempt one turn. Connector mode requires at least one currently enabled account with successful authenticated contact since startup. An empty reservation counts. If only paused or capped accounts have connected, readiness returns HTTP 503 with `connector_requires_worker` until an enabled account connects or a previously seen account becomes eligible again. A route-wide hold takes precedence. Contact history lasts until restart and does not guarantee the worker is still online.

`provider_live_verified` becomes true only after a completed reply has been recorded during this process run, with `reply_seen_at`. Browser startup, a login page or a successful local fixture is not external provider proof.

Browser mode runs one worker per registered account, including `default`. Each has its own signed-in profile, lock and receipts. The binding covers the provider and the entire set of account names, profile identities and URLs. A different pool cannot consume a job from the original pool. Browser mode rejects workspace grants. Connector file tools require an explicit workspace and a per-job grant on Windows, macOS and Linux. Confined command execution requires macOS with a working sandbox. The paired gadget backend is Linux-only and rejects workspace grants. An account attached to an already signed-in Aside profile has that profile's ID as its identity, so choosing another profile makes a different pool. `api_product.browser_session` in `GET /v1/capabilities` is `existing_profile` when any account of the pool is attached and `dedicated_profile` otherwise.

Omit the account for the first available worker, or pin a Chat Completions or Responses request with `extra_headers={"X-Worker-Account": "team-a"}` in the OpenAI SDK. For `POST /v1/jobs` use the `account` field. A pin participates in request identity. Changing it with the same explicit key returns HTTP 409. A worker that accepts a job owns its outcome, including a failed or uncertain delivery. A different account never retries that job.

`GET /v1/readiness` lists browser state and the latest reply time by profile under `browser_accounts`. Overall readiness requires at least one ready, enabled profile and an open route. `GET /v1/accounts` lists local usage, caps and holds. Use `POST /v1/accounts/{account}/pause` or `/resume` with an empty JSON object. The shared dispatch cap and any route-wide hold apply to every worker. Each profile's `session` is `dedicated_profile` or `existing_profile`.

Muse opens a fresh thread for each request. The current UI does not expose a stable account identity that this driver can verify, so readiness reports that limit rather than claiming a verified account ID.

The browser UI and private page endpoints can change. A layout, account or generation-state mismatch must stop with a reason; it must not switch to another provider or return cached page text as a new answer.

