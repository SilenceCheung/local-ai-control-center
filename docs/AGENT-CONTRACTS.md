# Agent contracts — Local AI gateway

8080 is an agent development runtime, not a chat product. Each P0 client has
its own dialect. Passing `hi` / `ok` is not acceptance.

Historical `docs/PRODUCTION-AGENT-VALIDATION.md` (2026-08-21 calculator) and
`scripts/soak_agent_serial.py` (20× `ok{i}`) are **not** production signatures.
Live evidence lives in `docs/AGENT-PRODUCTIVITY-EVIDENCE.md`.

## Shared facts

- Public origin: `http://127.0.0.1:8080`
- OpenAI-shaped clients append `/v1`. Claude / CodeG must **not**.
- API key: `local` (from `config.yaml`).
- Model id: `api.alias` (gateway rewrites any name to the loaded Target).
- One MLX slot. Overload is a fast 429 with `Retry-After` and
  `local_queue_full` / `local_queue_timeout`. Do not raise `MAX_QUEUE`.
- Settings **Agent per-turn output budget** (`runtime.default_max_tokens`)
  is the product knob. Ordinary turns stay 4096 unless the knob is smaller.
  Create-file artifact is at least 8192 when the knob is 4096+. That 8192
  is also the recommended `CLAUDE_CODE_MAX_OUTPUT_TOKENS`. Do **not** set
  64000 against this machine. `X-LocalAI-Profile: production` locks the
  ordinary cap. `deep` is opt-in (16384 / 900s).
- Claude Code’s “exceeded 64000 output tokens” is a **client** cap, not
  the active model context. The gateway publishes a 65536 production window
  and the separate proven hard runtime limit (`min(engine, model, tokenizer)`),
  and counts the rendered chat template.
  Oversized turns fail before taking the Metal slot; tool history is never
  silently truncated. Engine `length` maps to Anthropic `stop_reason=max_tokens`
  and Responses `status=incomplete` / `response.incomplete`; partial output is
  never disguised as a natural end. Gateway `finish_class` remains
  `budget_exhausted`. A matching session/tool retry within thirty minutes is
  promoted from the 4K production budget to the 8K/450s artifact profile.
- Task completion is a **class**, not a pelican HTML gate. Same failure family:
  silent budget clip, empty-dir glob nomatch, chat-dump instead of Write.
  `finish_reason=length` is `finish_class=budget_exhausted`, not an error.
  Empty `*.html` / `*.py` nomatch is not a gateway failure. L6
  (`scripts/check_artifact_job.py`) is the create-file class; default live
  case is `empty_write_py`. `LACC_L6_FULL=1` runs HTML + glob-recover too.
  L3 yard covers edit-in-repo. L5 remains cancel/queue only.
- Long jobs may opt into the durable task contract with
  `X-LocalAI-Task-ID`. A model `stop` only moves the task to `verifying`;
  `/gateway/tasks/{id}/complete` requires every file/external referee to pass.
  Checkpoints retain evidence digests, not prompts or tool logs. Non-stream
  retries may also use `X-LocalAI-Idempotency-Key`; streams recover through
  task checkpoints because replaying a partial SSE would be dishonest.

## P0 — Claude Code / CodeG (Anthropic)

- Origin: `ANTHROPIC_BASE_URL=http://127.0.0.1:8080` (no `/v1`, no trailing `/`).
- Live probes: `POST /v1/messages`, `POST /v1/messages?beta=true`,
  `POST /v1/messages/count_tokens`, `HEAD /api/hello`.
- Shape: trailing `system` after `user` must coalesce to the front.
- Tools: `tool_use` / `tool_result` / thinking block.
  Every engine `length` → Anthropic `stop_reason=max_tokens`, including a
  gateway-clipped 4096/8192 turn. Gateway `finish_class` stays
  `budget_exhausted`; a matching tool retry can promote to 8192/450s.

| Cap people mix up | What it actually is | What to set |
|---|---|---|
| Claude “64000 output tokens” | **Client** output cap | `CLAUDE_CODE_MAX_OUTPUT_TOKENS=8192`. Do not use 64000 here. |
| App 最大上下文 | Proven Engine KV / hard input window | Read `/v1/models.hard_context_window`; current recipe is 131072. Agent `context_window` defaults to 65536. |
| Settings Agent 单轮输出预算 | Recommended Claude env + create-file artifact ceiling | 4096 still recommends **8192**. Ordinary turns stay 4096. |
- Concurrency: CodeG may POST a second stream while the first is prefilling.
  The engine lease covers the entire SSE, not just response headers.
- Errors: engine HTTP 404 must become 503. Queue 429 must use the Anthropic
  error envelope (`type=error`) so Claude does not show “model does not exist”.
- Acceptance: a real repo task on `agent_yard`, not ACP `pong`. Create-file
  jobs (empty dir → file on disk) are the L6 class, not an HTML-only gate.

## P0 — Codex CLI (Responses)

- `wire_api = responses`, `base_url` includes `/v1`.
- First turn (stream or not) must store `function_call` in
  `data/response_memory.json`. Second turn uses `previous_response_id` +
  `function_call_output`.
- Memory is bounded (32) and atomically persisted so a gateway-only restart
  does not orphan the next Codex turn.
- Codex instruction blocks arrive as `role: developer`. Qwen only accepts
  `system` / `user` / `assistant` / `tool`. Gateway maps `developer` /
  `instruction` → `system`, `function` → `tool`, unknown → `user` before
  coalescing system turns. Engine 404 `Unexpected message role.` is a
  sanitize miss, not a missing model.
- Missing binary → `client_missing`. Protocol replay still must pass.

## P0 — Grok Build (Responses + auxiliary)

- Chat Completions or Responses. Main turns often carry ~20K prompt + large
  tool schemas.
- A short auxiliary stream (≤100 tokens, ≤1 tool, <8KB) yields the slot.
- Duplicate in-flight main turn → HTTP 409 `duplicate_inflight`.
- Acceptance: auxiliary + main concurrent once, then `agent_yard`.

## P0 — OpenCode (Chat Completions)

- `@ai-sdk/openai-compatible`, base `http://127.0.0.1:8080/v1`, key `local`.
- Streaming `tool_calls` deltas must assemble. Non-stream-only tests are
  insufficient.
- Same yard and referee pytest as the other P0 clients.

## P1 — Cursor / Cline / Roo Code

These speak the OpenCode Chat dialect. This wave does **not** run a separate
repo gate. The Agents page must say they share the OpenCode contract, not
“fully adapted”.

## Verification states

| Step | Honest values |
|---|---|
| install | `manual` (human) |
| config | `ready` (endpoint exists) |
| connect | `pass` / `seen` / `unknown` from User-Agent traffic |
| tools | `evidence` if a stored request from this agent had `tool_count>0`, else `absent` |
| long_request | `evidence` if a stored request had ≥2000 estimated input tokens or ≥10s duration, else `absent` |

Never show `unknown` for tools / long_request as if a check ran and was inconclusive.
