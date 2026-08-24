# Agent productivity evidence

Date: 2026-08-24
Alias: `Qwen3.8-27B-4bit`
Runtime: `running`

This file is the only live signature. `docs/PRODUCTION-AGENT-VALIDATION.md` and `scripts/soak_agent_serial.py` are historical / L2-adjacent and must not be used to claim production readiness.

| Level | Status | Detail |
|---|---|---|
| L0 | pass |  |
| L1 | pass |  |
| L2 | pass |  |
| L3 | pass |  |
| L4 | pass | 20 serial completions is a session-stability gate, not a production signature. |
| L5 | pass | queued/prefill/decode cancel measured. Metal 10s hard stop is not claimed. |
| L6 | pass | 3/3 create-file cases landed |

## P0 clients

{
  "claude-code": {
    "status": "pass",
    "binary": "/Users/silence/.local/node/bin/ccb",
    "returncode": 0,
    "referee": {
      "returncode": 0,
      "passed": true,
      "tail": "....                                                                     [100%]\n4 passed in 0.00s\n"
    },
    "tail": ":0,\"web_fetch_requests\":0},\"service_tier\":\"standard\",\"cache_creation\":{\"ephemeral_1h_input_tokens\":0,\"ephemeral_5m_input_tokens\":0},\"inference_geo\":\"\",\"iterations\":[],\"speed\":\"standard\"},\"modelUsage\":{\"Qwen3.8-27B-4bit\":{\"inputTokens\":28241,\"outputTokens\":1268,\"cacheReadInputTokens\":0,\"cacheCreationInputTokens\":0,\"webSearchRequests\":0,\"costUSD\":0.103743,\"contextWindow\":200000,\"maxOutputTokens\":32000}},\"permission_denials\":[],\"fast_mode_state\":\"off\",\"uuid\":\"b88a0fd9-1510-4360-a7ff-567471426ca3\"}\n"
  },
  "codex": {
    "status": "pass",
    "binary": "/Users/silence/.local/node/bin/codex",
    "returncode": 0,
    "referee": {
      "returncode": 0,
      "passed": true,
      "tail": "....                                                                     [100%]\n4 passed in 0.00s\n"
    },
    "tail": "d: Environment variable GITHUB_PAT_TOKEN for MCP server 'github' is not set\n2026-08-24T01:38:28.798341Z  WARN codex_mcp::rmcp_client: failed to initialize MCP client during shutdown: MCP startup failed: handshaking with MCP server failed: Send message error Transport [rmcp::transport::worker::WorkerTransport<rmcp::transport::streamable_http_client::StreamableHttpClientWorker<codex_rmcp_client::http_client_adapter::StreamableHttpClientAdapter>>] error: Auth required, when send initialize request\n"
  },
  "grok": {
    "status": "pass",
    "binary": "/Users/silence/.local/bin/grok",
    "returncode": 0,
    "referee": {
      "returncode": 0,
      "passed": true,
      "tail": "....                                                                     [100%]\n4 passed in 0.00s\n"
    },
    "tail": "nged\n\u001b[2m2026-08-24T01:39:45.390707Z\u001b[0m \u001b[33m WARN\u001b[0m Failed to fetch models: Auth(\"No auth credentials for cli-chat-proxy\")\n\u001b[2m2026-08-24T01:39:45.390801Z\u001b[0m \u001b[33m WARN\u001b[0m model refresh failed, leaving existing models unchanged\n\u001b[2m2026-08-24T01:39:45.390861Z\u001b[0m \u001b[33m WARN\u001b[0m Execution failed after 5 attempts\n\u001b[2m2026-08-24T01:39:49.306874Z\u001b[0m \u001b[33m WARN\u001b[0m Resident session actor exited unexpectedly; reaping as DeadFailed \u001b[3msession_id\u001b[0m\u001b[2m=\u001b[0m01a0316b-4bd5-7422-87fa-f2e910028bcb\n"
  },
  "opencode": {
    "status": "pass",
    "binary": "/Users/silence/.local/node/bin/opencode",
    "returncode": 0,
    "referee": {
      "returncode": 0,
      "passed": true,
      "tail": "....                                                                     [100%]\n4 passed in 0.00s\n"
    },
    "tail": "ut.py:5-6` — `average_line` raises `ValueError(\\\"count must not be zero\\\")` when `count == 0`\",\"time\":{\"start\":1787535643541,\"end\":1787535647044}}}\n{\"type\":\"step_finish\",\"timestamp\":1787535647052,\"sessionID\":\"ses_fce937490ffesHIgMEwpFJT77N\",\"part\":{\"id\":\"prt_0316d6146001nDwFy9LfRMtIm9\",\"reason\":\"stop\",\"messageID\":\"msg_0316d5029001p3RxqpvUao9XLD\",\"sessionID\":\"ses_fce937490ffesHIgMEwpFJT77N\",\"type\":\"step-finish\",\"tokens\":{\"input\":0,\"output\":0,\"reasoning\":0,\"cache\":{\"write\":0,\"read\":0}},\"cost\":0}}\n"
  }
}

## Verdict

- signed_through: `L5`
- v0.5.1-agent eligible: `True`
- session-stability gate: `True` (historical L4/L5 short run)
- long-run signed: `False` (2h/8h user-run soak not executed for this build)
- hard cancel: `not_claimed`
- create-file job class (L6): `True`

## L5 cancel phases

{
  "queued": {
    "phase": "queued",
    "status": "pass",
    "cancel_ok": true,
    "queued_id": "req_48ad4df5414044cd",
    "occupant_id": "req_f8f58608b22544fd",
    "occupant_survived": true,
    "waiter_status": 409,
    "waiter_code": "request_cancelled",
    "slot_clear_s": 0.016,
    "cancel_to_clear_s": 0.122,
    "hard_enough": true
  },
  "prefill": {
    "phase": "prefill",
    "status": "slow",
    "cancel_ok": true,
    "request_id": "req_a9220904446a4602",
    "slot_clear_s": 54.009,
    "cancel_to_clear_s": 54.025,
    "engine_busy": true,
    "hard_enough": false,
    "note": "20K unique prefix; Metal 10s hard stop is not claimed if status=slow."
  },
  "decode": {
    "phase": "decode",
    "status": "pass",
    "cancel_ok": true,
    "request_id": "req_d6ccb9a7f6e945d9",
    "slot_clear_s": 7.965,
    "cancel_to_clear_s": 7.988,
    "engine_busy": true,
    "hard_enough": false,
    "note": "Cancel after first SSE chunk. Metal 10s hard stop is not claimed if status=slow."
  }
}

Prefill/decode `slow` means the gateway accepted cancel but the slot took >10s to empty. That is not a Metal hard stop.
