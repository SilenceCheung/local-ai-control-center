# Agent productivity evidence

Date: 2026-08-23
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
    "tail": ":0,\"web_fetch_requests\":0},\"service_tier\":\"standard\",\"cache_creation\":{\"ephemeral_1h_input_tokens\":0,\"ephemeral_5m_input_tokens\":0},\"inference_geo\":\"\",\"iterations\":[],\"speed\":\"standard\"},\"modelUsage\":{\"Qwen3.8-27B-4bit\":{\"inputTokens\":28255,\"outputTokens\":1256,\"cacheReadInputTokens\":0,\"cacheCreationInputTokens\":0,\"webSearchRequests\":0,\"costUSD\":0.103605,\"contextWindow\":200000,\"maxOutputTokens\":32000}},\"permission_denials\":[],\"fast_mode_state\":\"off\",\"uuid\":\"6fbea8a7-a2ad-41ae-930c-d637ce208171\"}\n"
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
    "tail": "39fb443d4..f036a964660913fc09ceec13e9d697c14756463a\n--- a/pricing.py\n+++ b/pricing.py\n@@ -2,4 +2,4 @@\n \n \n def line_total(qty: float, unit_price: float) -> float:\n-    raise NotImplementedError(\"implement line_total\")\n+    return qty * unit_price\ndiff --git a/sku.py b/sku.py\nindex e2840382678743a3ae53f98ab43a62c67d9dbe96..197697dbad579cfc784a84ec8f7085d0f6d387b8\n--- a/sku.py\n+++ b/sku.py\n@@ -2,4 +2,4 @@\n \n \n def normalize_sku(code: str) -> str:\n-    return code\n+    return code.strip().upper()\n\n"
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
    "tail": "\n- `sku.py` — `normalize_sku` now returns `code.strip().upper()`.\n- `pricing.py` — `line_total` returns `qty * unit_price` (was `NotImplementedError`).\n- `inventory.py` — `reserve` raises `ValueError(\"insufficient stock\")` when `qty > available`, before mutating the stock dict (so the stock stays at 2 in the test).\n- `checkout.py` — `average_line` raises `ValueError(\"count must not be zero\")` when `count == 0`.\n\n`uv run --with pytest pytest -q test_yard.py` → `4 passed`. No tests were modified.\n"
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
    "tail": "ut.py:5-6` — `average_line` raises `ValueError(\\\"count must not be zero\\\")` when `count == 0`\",\"time\":{\"start\":1787492794618,\"end\":1787492796623}}}\n{\"type\":\"step_finish\",\"timestamp\":1787492796629,\"sessionID\":\"ses_fd1215f17ffeTWnludxkNNqjiv\",\"part\":{\"id\":\"prt_02edf88d0001VIU44Dg1gQ2HFl\",\"reason\":\"stop\",\"messageID\":\"msg_02edf7f20001tWdZ2w7dtVl0w7\",\"sessionID\":\"ses_fd1215f17ffeTWnludxkNNqjiv\",\"type\":\"step-finish\",\"tokens\":{\"input\":0,\"output\":0,\"reasoning\":0,\"cache\":{\"write\":0,\"read\":0}},\"cost\":0}}\n"
  }
}

## Verdict

- signed_through: `L5`
- v0.5.1-agent eligible: `True`
- long-run signed: `True`
- hard cancel: `not_claimed`
- create-file job class (L6): `True`

## L5 cancel phases

{
  "queued": {
    "phase": "queued",
    "status": "pass",
    "cancel_ok": true,
    "queued_id": "req_80e22e9575794bde",
    "occupant_id": "req_ef57a87cec6247d3",
    "occupant_survived": true,
    "waiter_status": 409,
    "waiter_code": "request_cancelled",
    "slot_clear_s": 0.006,
    "cancel_to_clear_s": 0.098,
    "hard_enough": true
  },
  "prefill": {
    "phase": "prefill",
    "status": "slow",
    "cancel_ok": true,
    "request_id": "req_ee386021f166400c",
    "slot_clear_s": 52.082,
    "cancel_to_clear_s": 52.091,
    "engine_busy": true,
    "hard_enough": false,
    "note": "20K unique prefix; Metal 10s hard stop is not claimed if status=slow."
  },
  "decode": {
    "phase": "decode",
    "status": "pass",
    "cancel_ok": true,
    "request_id": "req_ea91c73605ac4d86",
    "slot_clear_s": 8.538,
    "cancel_to_clear_s": 8.548,
    "engine_busy": true,
    "hard_enough": false,
    "note": "Cancel after first SSE chunk. Metal 10s hard stop is not claimed if status=slow."
  }
}

Prefill/decode `slow` means the gateway accepted cancel but the slot took >10s to empty. That is not a Metal hard stop.
