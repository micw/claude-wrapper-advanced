# claude-wrapper-advanced

**An advanced wrapper that exposes the Claude Code CLI as an OpenAI-compatible REST API** —
driven by your **Pro/Max subscription** instead of separate API credits.

Endpoints: `/v1/chat/completions` and `/v1/responses` (both streaming + non-streaming), `/v1/models`,
plus `/healthz` and `/metrics` — and `/wire/v1/*`, our own vocabulary for everything the OpenAI
formats have no field for ([WIRE.md](WIRE.md)).
Design and rationale live in [KONZEPT.md](KONZEPT.md), the runs behind the numbers in
[MESSUNGEN.md](MESSUNGEN.md).

## Why "advanced"?

A naive wrapper just pipes text through `claude -p`. This one does the hard parts that make it a
genuine drop-in OpenAI backend:

- **Native tool calling** — a request's `tools` become real MCP tools, so Claude emits a *native*
  `tool_use`; we capture it (MCP stall + interrupt) and return standard OpenAI `tool_calls`. No brittle
  scraping of the model's prose.
- **Faithful history replay** — the entire OpenAI `messages` array (including prior tool calls/results)
  is reconstructed into a single prompt the CLI accepts, so multi-turn conversations and tool loops work.
- **Warm process pool** — CLI processes stay alive and are recycled via `/clear`, bucketed by
  model + toolset, with liveness checks, retry-on-dead and idle eviction. Saves the ~0.8 s spawn/init per call.
- **Prompt-cache aware** — a stable tool/system prefix yields high cache-hit rates (tracked live at `/metrics`).
- **Vision** — inline OpenAI `image_url` parts (base64 data URI) become native image blocks, so
  pasting a screenshot in Open WebUI & Co. just works, in the current turn and in history.
- **Visible thinking progress** — opus at high effort can reason for minutes before the first
  token. We stream `reasoning_content` lines (`Thinking… · 2.9k tokens`) so the client shows
  progress instead of a dead connection. The CLI redacts the reasoning *text*, so this is a
  progress indicator built from `estimated_tokens`, never invented reasoning.
- **Per-request effort control** — OpenAI `reasoning_effort`, OpenRouter `reasoning.effort`, or a
  model-name suffix like `opus:max` (the model picker doubles as an effort selector).
- **Explicit model list** — a finite, hand-kept registry (`app/config.py`), exposed without the
  `claude-` prefix: `fable-5-2`, `fable-5-1`, `fable-5`, `opus-5-5`, `opus-5`, `opus-4-8`,
  `sonnet-5-5`, `sonnet-5`, `sonnet-4-6`, `haiku-5-5`, `haiku-4-5`, plus the
  aliases `opus`/`sonnet`/`fable`/`haiku` resolved *by us* — CLI aliases drift with the CLI version.
  An unknown model is a **404 `model_not_found`**, an unsupported effort a **400 `invalid_value`**
  naming the valid levels; neither silently falls back to a default. Effort levels and their native
  defaults follow Claude Code rather than bare API defaults: Fable 5.2, Opus 5.5, Sonnet 5.5,
  and Haiku 5.5 all default to `medium` and support all five effort levels; Haiku 4.5 has none.
  Family aliases select these latest versions, and `/v1/models` declares them
  OpenRouter-style (`supported_efforts`, `default_effort`, `context_length`, `name`).
- **Chat-shaped system prompt** — the CLI's default prompt frames the model as a terminal/coding
  agent with file & shell tools that don't exist here (1.4k token on Opus, 6.6k on Sonnet/Haiku).
  With `REPLACE_SYSTEM_PROMPT=1` (default) `SYSTEM_PROMPT_FILE` (`system-prompts/chat.txt`, ~460 token)
  **replaces** it via `--system-prompt`. Replacing drops the default's model identity and per-model
  knowledge-cutoff line (which the model otherwise under-guesses by ~a year, verified), so the wrapper
  re-injects both per model from the registry in [`app/config.py`](app/config.py). Set
  `REPLACE_SYSTEM_PROMPT=0` to leave the default untouched. Either way a leading client system message
  is **always appended** on top via `--append-system-prompt` (it wins on conflict) and is part of the
  pool bucket key. Tool-use survives (the contract lives in `tools[]`, not the prompt) and today's
  date reaches the model via a `<system-reminder>` in the user turn.
- **Real usage & nominal cost** — OpenAI `usage` plus an OpenRouter-style virtual list-price `cost`, with cache read/write token stats and explicit call/turn/null coverage.
- **Observability** — `/metrics` exposes latency bands (ttft / spawn / overhead), cache hit-rate and
  every quota window the account has, each keeping its own last reading.
- **Quota as a first-class surface** — a fail-open Bun preload captures the official CLI turn's
  rate-limit response headers without proxying TLS. `GET /wire/v1/usage` reports global and
  Fable-scoped windows with independent ages; stale data triggers tiny Haiku/Fable CLI probes.
  `?force=global|fable-5|all` bypasses age caching, and fresh snapshots also arrive as `quota`
  events in the native turn stream.
- **Subscription-native & ToS-clean** — uses the official CLI login, never extracts tokens or touches the
  raw API. Ships as a non-root container with in-container login.

## How it works (in short)

- The entire OpenAI history is flattened into **one** prompt (otherwise the CLI would reply to every user message).
- Earlier tool calls/results are rendered as **text** (the CLI rejects injected tool blocks — but it trusts the text).
- **Images** are the exception to "flatten to text": they are passed to the CLI as native `image`
  blocks (base64), placed right before the text of their message. Images that can't be passed through
  (too large, unsupported format, remote URL) are dropped with a note in the history, so the model
  says *what* is missing instead of ignoring it.
- **Remote image URLs are deliberately not supported.** Letting the backend fetch them
  (`source.type: "url"`) fails in practice — robots.txt, or hosts it can't reach such as Open WebUI's
  own `/cache/image/…` — and that failure 400s the *whole* request. Fetching them in the wrapper
  instead would break determinism: the history is re-sent every turn, so the same URL would be
  re-fetched every turn, and any byte change invalidates the cache prefix. If someone wants an image
  from a link, a web-fetch tool on the client side is the right place — then the content is a regular
  part of the session instead of an invisible side effect.
- The request's tools are declared as **real MCP tools** → Claude emits a **native** `tool_use`. Our MCP server **stalls** on the call, we read the call from the stream and return it as OpenAI `tool_calls` (the **client** executes the tool).
- Process model: a **reuse pool** keeps warm CLI processes alive and recycles them via `/clear` (bucketed by model + toolset). It falls back to one-shot when disabled (`POOL_ENABLED=0`).

## The Responses API (`/v1/responses`)

The OpenAI Responses API is supported **in addition to** Chat Completions — same pipeline, same
prompt building, so history flattening, images, tool capture and prompt caching behave identically.
Point a client at it by setting that connection's API type to `responses` (Open WebUI: *Connections
→ API type*); it then POSTs to `<base-url>/responses`.

What it buys over Chat Completions: reasoning is its own typed output item, so the thinking progress
lives in `summary` where it belongs instead of in the same field other models use for real reasoning
text — and clients **replace** that summary part rather than appending it, so the line updates in
place (hence the much shorter `THINKING_INTERVAL_RESPONSES`).

Supported: `input` as a string or as items (`message` with `input_text`/`output_text`/`input_image`,
`function_call`, `function_call_output`), `instructions`, `tools` in the flat Responses form,
`stream`, and the `model` suffix / `reasoning.effort` for effort control. Streaming emits
`response.created → in_progress → output_item.added/done → completed`, with
`response.output_text.delta`, `response.function_call_arguments.delta/done` and
`response.reasoning_summary_part.added/done`.

The terminal event is always `response.completed`, even when the status inside it is
`incomplete`. The spec would call for `response.incomplete`, but clients do not act on it — Open
WebUI's handler returns no metadata for it, so `usage` and the done signal are lost and the message
never finishes. The status and `incomplete_details` are in the envelope either way.

`usage` carries `output_tokens_details.reasoning_tokens` — the real thinking-token count from the
CLI's `message_delta` event where the turn produced one, and the summed `estimated_tokens` of the
thinking events otherwise (an interrupted turn keeps the estimate). Measured on one turn: 490 real
against 450 estimated. It stays capped at `output_tokens`, which matters for the estimated case.
The chat endpoint reports the same under `completion_tokens_details.reasoning_tokens`. A truncated
answer comes back as `status: "incomplete"` with `incomplete_details`, mirroring
`finish_reason: "length"` on the chat side.

**Deliberately not supported: server-side state.** `previous_response_id` is rejected with a 400 —
silently ignoring it would answer with half the conversation missing, which surfaces as a wrong
answer rather than an error. `store` is accepted and ignored, since we never persist anything.
Open WebUI is stateless by default (`ENABLE_RESPONSES_API_STATEFUL=False`), so this needs no
configuration. `store` is accepted and ignored, `background: true` is rejected (nothing would be
stored to poll for), and `GET`/`DELETE /v1/responses/{id}` plus `/cancel` answer **501** rather than
a 404 that would read like "unknown id". Built-in server-side tools (`web_search`, `file_search`, …)
are dropped: they would run inside OpenAI's infrastructure, which we are not.

Not implemented: structured outputs (`text.format`) — the CLI cannot enforce a JSON schema, and
faking it in the prompt would promise a guarantee we cannot keep. `max_output_tokens`, `temperature`
and `top_p` are ignored, exactly as on the chat endpoint, because the CLI exposes no such knobs.

## Requirements

1. **Claude Code CLI installed and logged in:**
   ```bash
   claude          # start once and run /login
   claude auth status   # should show "logged in"
   ```
2. Python 3.11+.

## Install & run

```bash
cd ~/git/claude-test
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env      # optionally adjust (port, API_KEY, DEFAULT_MODEL)
./run.sh                  # or: uvicorn app.main:app --port 8000
```

The server then runs on `http://127.0.0.1:8000`.

JSON request bodies are limited to **32 MiB** by default (`MAX_REQUEST_BODY_BYTES=33554432`),
matching nginx `client_max_body_size 32m`. The limit also applies to chunked requests without a
`Content-Length` header.

## Docker

The image bundles the official Claude Code CLI (via npm) and runs as a **non-root** user
(Claude Code refuses `--dangerously-skip-permissions` as root, which the MCP tool path needs).

```bash
cp .env.example .env        # optional: adjust API_KEY, DEFAULT_MODEL, PROXY_PORT
docker compose up -d --build
```

The container **starts even without authentication** — it stays up and logs a login hint so you
can sign in from inside. There are two ToS-clean ways to authenticate your subscription:

**A) Interactive login (recommended, persistent).** Log in once inside the running container;
credentials land in a mounted volume and the CLI refreshes them itself:

```bash
docker compose exec proxy claude /login     # opens a URL — authorize, paste the code back
docker compose restart proxy                # optional; picks up the login immediately
curl -s localhost:8000/healthz | jq         # -> "authenticated": true
```

**B) Long-lived token (headless/CI).** `claude setup-token` is the official subscription-scoped
command (not credential extraction — ToS-clean). Generate it, then set it in `.env`:

```bash
docker compose exec proxy claude setup-token   # prints a ~1-year token
# put it in .env as CLAUDE_CODE_OAUTH_TOKEN=..., then:
docker compose up -d
```

Until authenticated, `/v1/*` requests return **503** with a clear message, and `/healthz`
reports `"authenticated": false`. The published port is `127.0.0.1:${PROXY_PORT:-8000}` (localhost
only).

**The bundled CLI is pinned (`CLAUDE_VERSION=2.1.327`) on purpose.** Keyless offline assumptions
passed with an isolated, logged-out home; paid backend checks require separate authorization before
rollout. See [upgrade evidence and remaining checks](tests/CLI-UPGRADE.md). To evaluate another CLI,
install it locally (never upgrade the production/global CLI), then run the reviewed suite:

```bash
npm install @anthropic-ai/claude-code@<x.y.z> --prefix /tmp/cli
CLAUDE_BIN=/tmp/cli/node_modules/@anthropic-ai/claude-code-linux-x64/claude \
  python tests/assumptions.py
```

**Don't run the proxy from inside a Claude Code session** without the env scrubbing the wrapper does
for you (`child_env()` in [`app/cli_driver.py`](app/cli_driver.py)). A parent session exports
`CLAUDE_CODE_ENTRYPOINT`, and since CLI 2.1.198 the child then puts a scratchpad path *with a session
UUID* into its system prompt. Every `/clear` mints a new UUID, so the cached prefix never matches and
the entire history is re-written each turn — measured: 100% `cache_read` drops to 0%, nothing errors,
it just gets ~18× more expensive per follow-up turn. `env.no_parent_session` guards this.

## Quick test (curl)

```bash
# Models
curl -s localhost:8000/v1/models | jq

# Chat (non-streaming)
curl -s localhost:8000/v1/chat/completions -H 'content-type: application/json' -d '{
  "model":"sonnet",
  "messages":[{"role":"user","content":"Say hello in exactly one word."}]
}' | jq '.choices[0].message'

# Tool call (model should request the tool -> finish_reason=tool_calls)
curl -s localhost:8000/v1/chat/completions -H 'content-type: application/json' -d '{
  "model":"sonnet",
  "messages":[{"role":"user","content":"What is the weather in Berlin? Use the tool."}],
  "tools":[{"type":"function","function":{"name":"get_weather","description":"Live weather for a city",
    "parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]
}' | jq '.choices[0]'

# Streaming
curl -sN localhost:8000/v1/chat/completions -H 'content-type: application/json' -d '{
  "model":"sonnet","stream":true,
  "messages":[{"role":"user","content":"Count from 1 to 5."}]
}'

# Prometheus exposition (the existing /metrics endpoint remains JSON)
curl -s localhost:8000/metrics/prometheus
```

`/metrics/prometheus` exposes cumulative token counters by canonical model and category
(`input_uncached`, `cache_read`, `cache_write`, `output`, `reasoning`). Quota gauges come from the
response-header cache used by `/wire/v1/usage`, including group, window length, reset and observation
timestamps. It also exports Claude's nominal API list-price cost deltas by attribution scope
(`call`, `turn`, or `unattributed`), plus observation and covered-request counters. These values are
not subscription billing. Scraping never starts a quota probe; ordinary turns refresh the gauges and
unknown values are omitted rather than reported as zero. Counters reset when the wrapper process
restarts.

## VS Code / Copilot

Copilot Chat can use its own OpenAI-compatible endpoints (BYOK). Prefer VS Code's built-in
**Custom Endpoint** provider (`vendor: "customendpoint"`, `apiType: "chat-completions"`) — no third-party
extension needed. Note that VS Code does **not** auto-discover models via `/v1/models`; you list them
manually, and the token window shown in the UI comes from each model's `maxInputTokens` in the config
(not from this API):

```json
{
  "name": "Claude-CLI",
  "vendor": "customendpoint",
  "apiType": "chat-completions",
  "apiKey": "any-value-if-API_KEY-empty",
  "models": [
    { "id": "opus",   "url": "http://127.0.0.1:8000/v1/chat/completions",
      "maxInputTokens": 1000000, "maxOutputTokens": 128000,
      "capabilities": { "toolCalling": true } },
    { "id": "sonnet", "url": "http://127.0.0.1:8000/v1/chat/completions",
      "maxInputTokens": 200000,  "maxOutputTokens": 16000 }
  ]
}
```

Set `apiKey` to any value if `API_KEY` in `.env` is empty; otherwise use exactly that value.
Alternatively, extensions like **Continue** or **Cline** accept any OpenAI-compatible URL — point them at
`http://localhost:8000/v1`.

Always run the curl quick test before testing in the editor.

## Known limitations (details in KONZEPT.md)

- **No parallel `tool_calls`** (max. 1 tool call per response; multi-tool is sequential).
- **No reasoning/thinking *text*.** The CLI emits `thinking_delta` events while the model reasons,
  but they are redacted — `{"thinking": "", "estimated_tokens": 150}`. We forward the progress line
  described above, never the reasoning itself, because there is none to forward.
  `cli.thinking_is_redacted` fails the day this changes.
- Latency is inference-dominated (~3s/turn; one tool round-trip = 2 turns).
- **Timeouts are idle-based, not wall-clock.** A turn is aborted after `IDLE_TIMEOUT` seconds of
  *silence*, not after a fixed total duration — a total deadline kills long but healthy turns
  (production: first token at 164.9s, killed by the old 180s cap at 180s). `REQUEST_TIMEOUT` is
  just a backstop. Raise `IDLE_TIMEOUT` only if `cli.streams_continuously` reports gaps near it.
- **A single CLI event can be megabytes.** The final `assistant`/`result` event carries the whole
  answer on one line, so the stream reader is created with `STREAM_LIMIT` (16 MiB) instead of
  asyncio's 64 KiB default — that default cut off large multi-file answers mid-stream. A line
  beyond the limit still ends the turn (the buffer is unrecoverable), but as an `overlong_line`
  error event, not as a truncated response body.
- Claude reports `total_cost_usd` only on a full result. Native Wire therefore marks a direct result as `scope: call`, a tool chain as `scope: turn` only when every deferred request names the same `session_id`, and every ambiguous delta as `scope: null`; consumers must not attribute null-scope cost.
- **A model can emit tool arguments that are not JSON**, and the CLI then hands us
  `{"__unparsedToolInput": {"raw": "…", "len": N}}` instead of the arguments. That marker is
  *not* forwarded as an argument object — doing so produces valid JSON, the client executes
  the call and fails deep inside the tool on a missing field (`Error: 'pattern'`) rather than
  on the real problem. Instead the original text goes out verbatim as `arguments`, which is
  contract-conform: OpenAI's `arguments` is a string that *may* contain invalid JSON, and every
  client has to handle that. `raw` is truncated at 2048 characters by the CLI, so a fragment
  that happens to parse on its own gets an explicit `/* input JSON failed to parse — N bytes,
  M shown */` appended: it must never be executed as if it were the whole call.

## Assumption tests

This proxy is built on ~30 behaviours of the Claude Code CLI and the Anthropic backend that were
established empirically (the CLI replies to every message, native `tool_use` capture, text-injected
tool results are trusted, block-level prompt caching, the `ttl` requirement on `cache_control`, the
result/usage JSON shape, …). A CLI update can silently break any of them.

[`tests/assumptions.py`](tests/assumptions.py) encodes these as an executable checklist that exercises
the real CLI **and** our wrapper, and reports PASS/FAIL/SKIP per assumption. Run it whenever the CLI
is upgraded — Tier 1 is offline and free (catches renamed/removed flags instantly), Tier 2 verifies
behaviour against the backend:

```bash
python -m unittest discover -s tests -t .   # unit tests: free, ~5ms, no CLI/backend needed
python tests/assumptions.py --offline       # fast, no backend
python tests/assumptions.py                 # full (needs login, costs a few tokens)
```

Everything decidable without the model lives in [`tests/test_translate.py`](tests/test_translate.py)
as plain `unittest` (no pytest dependency) — history flattening, image handling and limits, and the
byte-stability of the history prefix that the whole caching design rests on.

See [tests/README.md](tests/README.md) for the workflow and how to add an assumption.
