# Agent compatibility contract

The gateway supports three public wire contracts on one stable origin:

| Client class | Wire contract | Required routes | Current local gate |
|---|---|---|---|
| Codex CLI | OpenAI Responses | `/v1/models`, `/v1/responses` | P0 E2E yard |
| Claude Code / `ccb` | Anthropic Messages | `/v1/messages`, `/v1/messages/count_tokens` | P0 E2E yard |
| OpenCode / Grok Build | OpenAI Chat Completions | `/v1/models`, `/v1/chat/completions` | P0 E2E yard |
| Cursor / Cline / Roo Code | OpenAI Chat Completions | same as OpenCode | P1 shared contract |

`config/agent-contracts.yaml` records the client versions used for the latest
contract gate. Run `scripts/check_agent_contracts.py` after upgrading a CLI.
Version drift does not automatically mean failure, but it requires rerunning
`scripts/productivity_matrix.py` before claiming compatibility.

The model limit exposed to clients is computed at runtime as the smallest of
the engine, model, and tokenizer limits. For the current Qwen3.8 recipe this is
131072 tokens, despite the tokenizer advertising 262144. The gateway counts
the rendered chat template and rejects oversized turns before they occupy the
single Metal slot. It never silently removes tool history.

For user-run long validation:

```bash
.venv/bin/python scripts/soak_production.py --hours 2
.venv/bin/python scripts/soak_production.py --hours 8
```

These tests are intentionally not run during normal builds. A result file under
`data/soak/` is evidence only for the exact build, model files, recipe, and
client versions that produced it.
