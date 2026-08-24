"""Agent integration descriptors: per-tool config snippets + live status.

Status semantics (honest):
- connected      : the gateway has seen requests from this client recently
- seen_before    : traffic exists but is older than 30 minutes
- unknown        : no traffic observed — we cannot know if it is configured

tools / long_request are never "unknown". They are `evidence` or `absent`.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

from backend.core.config import GATEWAY_STATS_PATH, agent_output_budget, load_config
from backend.core.context_window import context_capabilities

RECENT_S = 30 * 60
LONG_INPUT_TOKENS = 2000
LONG_DURATION_S = 10.0
P1_CHAT_IDS = {"cursor", "cline", "roo-code"}


def _origin() -> str:
    cfg = load_config()
    return f"http://{cfg['api']['host']}:{cfg['api']['port']}"


def _base_url() -> str:
    return _origin() + "/v1"


def _alias() -> str:
    return load_config()["api"]["alias"]


def _gateway_stats() -> dict[str, Any]:
    try:
        with open(GATEWAY_STATS_PATH) as f:
            raw = json.load(f)
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _agents_seen(stats: dict[str, Any] | None = None) -> dict[str, float]:
    blob = stats if stats is not None else _gateway_stats()
    seen = blob.get("agents_seen") or {}
    return seen if isinstance(seen, dict) else {}


def _recent_for_agent(stats: dict[str, Any], gateway_name: str) -> list[dict[str, Any]]:
    rows = stats.get("recent_requests") or []
    out: list[dict[str, Any]] = []
    if not isinstance(rows, list):
        return out
    for row in rows:
        if isinstance(row, dict) and row.get("agent") == gateway_name:
            out.append(row)
    return out


def evidence_for(gateway_name: str, stats: dict[str, Any] | None = None) -> dict[str, Any]:
    """Derive tools / long_request from stored traces. No guesswork."""
    blob = stats if stats is not None else _gateway_stats()
    mine = _recent_for_agent(blob, gateway_name)
    tools = "absent"
    long_request = "absent"
    last_request_id = None
    last_reject_code = None
    last_at = None
    for row in mine:
        last_request_id = row.get("request_id") or last_request_id
        last_at = row.get("finished_at") or row.get("submitted_at") or last_at
        err = row.get("error_type") or row.get("queue_reason")
        if err:
            last_reject_code = err
        tool_count = row.get("tool_count")
        if tool_count is None:
            shape = row.get("shape") if isinstance(row.get("shape"), dict) else {}
            tool_count = shape.get("tool_count")
        try:
            if int(tool_count or 0) > 0:
                tools = "evidence"
        except (TypeError, ValueError):
            pass
        tokens = row.get("estimated_input_tokens")
        if tokens is None:
            shape = row.get("shape") if isinstance(row.get("shape"), dict) else {}
            tokens = shape.get("estimated_input_tokens")
        duration_ms = row.get("total_ms")
        try:
            duration_s = float(duration_ms) / 1000.0 if duration_ms is not None else 0.0
        except (TypeError, ValueError):
            duration_s = 0.0
        try:
            token_n = int(tokens or 0)
        except (TypeError, ValueError):
            token_n = 0
        if token_n >= LONG_INPUT_TOKENS or duration_s >= LONG_DURATION_S:
            long_request = "evidence"
    sched = blob.get("scheduler") if isinstance(blob.get("scheduler"), dict) else {}
    if last_reject_code is None and mine:
        last_reject_code = sched.get("last_reject_code")
    return {
        "tools": tools,
        "long_request": long_request,
        "last_request_id": last_request_id,
        "last_reject_code": last_reject_code,
        "last_at": last_at,
    }


def agent_catalog() -> list[dict[str, Any]]:
    base, alias, key = _base_url(), _alias(), load_config()["api"]["api_key"]
    context_window = int(context_capabilities()["effective_context_tokens"])
    output_limit = int(agent_output_budget())
    stats = _gateway_stats()
    seen = _agents_seen(stats)
    now = time.time()

    def status_of(gateway_name: str) -> str:
        ts = seen.get(gateway_name)
        try:
            ts_n = float(ts) if ts is not None else 0.0
        except (TypeError, ValueError):
            ts_n = 0.0
        if ts_n and now - ts_n < RECENT_S:
            return "connected"
        if ts_n:
            return "seen_before"
        return "unknown"

    def verification(gateway_name: str, status: str) -> dict[str, str]:
        ev = evidence_for(gateway_name, stats)
        connect = {"connected": "pass", "seen_before": "seen"}.get(status, "unknown")
        return {
            "install": "manual",
            "config": "ready",
            "connect": connect,
            "tools": ev["tools"],
            "long_request": ev["long_request"],
        }

    def extras(gateway_name: str) -> dict[str, Any]:
        ev = evidence_for(gateway_name, stats)
        tier = "p1" if gateway_name in P1_CHAT_IDS else "p0"
        row: dict[str, Any] = {
            "tier": tier,
            "last_request_id": ev["last_request_id"],
            "last_reject_code": ev["last_reject_code"],
        }
        if tier == "p1":
            row["instruction_key_note"] = "agent.contract.p1_chat"
            row["contract_note"] = (
                "P1: Chat Completions contract is shared with OpenCode. "
                "This wave has no separate repo gate."
            )
        return row

    return [
        {
            "id": "cursor",
            "name": "Cursor",
            "status": status_of("cursor"),
            "protocol": "openai",
            "instruction_key": "agent.guide.cursor",
            "instruction_args": {"base": base, "key": key, "model": alias},
            "instructions": (
                "Cursor Settings → Models → API Keys → enable 'Override OpenAI Base URL', "
                f"set Base URL to {base} and API key to '{key}'. Then add a custom model "
                f"named '{alias}'. Note: some Cursor features route through Cursor's cloud "
                "and cannot use a purely local endpoint. P1: shares the OpenCode Chat contract."
            ),
            "verification": verification("cursor", status_of("cursor")),
            "config": {"base_url": base, "api_key": key, "model": alias,
                       "context_window": context_window, "max_output_tokens": output_limit},
            **extras("cursor"),
        },
        {
            "id": "codex",
            "name": "Codex CLI",
            "status": status_of("codex"),
            "protocol": "openai",
            "instruction_key": "agent.guide.codex",
            "instruction_args": {"base": base, "key": key, "model": alias},
            "instructions": (
                "Add a model provider to ~/.codex/config.toml. Codex talks OpenAI Responses; "
                "the local gateway translates it to Chat Completions."
            ),
            "verification": verification("codex", status_of("codex")),
            "config_snippet": (
                f'[model_providers.local]\nname = "Local AI"\nbase_url = "{base}"\n'
                f'env_key = "LOCAL_AI_KEY"   # export LOCAL_AI_KEY={key}\n'
                'wire_api = "responses"\n\n'
                f'[profiles.local]\nmodel_provider = "local"\nmodel = "{alias}"'
            ),
            "config": {"base_url": base, "api_key": key, "model": alias,
                       "context_window": context_window, "max_output_tokens": output_limit},
            **extras("codex"),
        },
        {
            "id": "opencode",
            "name": "OpenCode",
            "status": status_of("opencode"),
            "protocol": "openai",
            "instruction_key": "agent.guide.opencode",
            "instruction_args": {"base": base, "key": key, "model": alias},
            "instructions": "Add to ~/.config/opencode/opencode.json under \"provider\":",
            "verification": verification("opencode", status_of("opencode")),
            "config_snippet": json.dumps({
                "provider": {
                    "local-ai": {
                        "npm": "@ai-sdk/openai-compatible",
                        "name": "Local AI",
                        "options": {"baseURL": base, "apiKey": key},
                        "models": {alias: {
                            "name": "Qwen3.8 27B (local)",
                            "limit": {"context": context_window, "output": output_limit},
                        }},
                    }
                }
            }, indent=2),
            "config": {"base_url": base, "api_key": key, "model": alias,
                       "context_window": context_window, "max_output_tokens": output_limit},
            **extras("opencode"),
        },
        {
            "id": "cline",
            "name": "Cline",
            "status": status_of("cline"),
            "protocol": "openai",
            "instruction_key": "agent.guide.cline",
            "instruction_args": {"base": base, "key": key, "model": alias},
            "instructions": (
                "Cline Settings → API Provider → 'OpenAI Compatible'. "
                f"Base URL: {base} · API Key: {key} · Model ID: {alias}. "
                "P1: shares the OpenCode Chat contract."
            ),
            "verification": verification("cline", status_of("cline")),
            "config": {"base_url": base, "api_key": key, "model": alias,
                       "context_window": context_window, "max_output_tokens": output_limit},
            **extras("cline"),
        },
        {
            "id": "roo-code",
            "name": "Roo Code",
            "status": status_of("roo-code"),
            "protocol": "openai",
            "instruction_key": "agent.guide.roo",
            "instruction_args": {"base": base, "key": key, "model": alias},
            "instructions": (
                "Roo Code Settings → Providers → 'OpenAI Compatible'. "
                f"Base URL: {base} · API Key: {key} · Model: {alias}. "
                "P1: shares the OpenCode Chat contract."
            ),
            "verification": verification("roo-code", status_of("roo-code")),
            "config": {"base_url": base, "api_key": key, "model": alias,
                       "context_window": context_window, "max_output_tokens": output_limit},
            **extras("roo-code"),
        },
        {
            "id": "grok",
            "name": "Grok Build",
            "status": status_of("grok"),
            "protocol": "openai",
            "instruction_key": "agent.guide.grok",
            "instruction_args": {"base": base, "key": key, "model": alias},
            "instructions": (
                "Add a custom model to ~/.grok/config.toml. Grok Build launches a small "
                "auxiliary stream beside the full agent turn; the gateway classifies and "
                "schedules those requests so the production turn gets the single MLX slot."
            ),
            "verification": verification("grok", status_of("grok")),
            "config_snippet": (
                f'[model.local-qwen]\nmodel = "{alias}"\nbase_url = "{base}"\n'
                f'name = "Local Qwen3.8 27B DFlash2"\nenv_key = "LOCAL_AI_KEY"\n'
                'api_backend = "chat_completions"\ntemperature = 0.0\n'
                f'max_completion_tokens = {min(4096, output_limit)}\n'
                f'context_window = {context_window}\n'
                'stream_tool_calls = true'
            ),
            "config": {"base_url": base, "api_key": key, "model": alias,
                       "context_window": context_window, "max_output_tokens": output_limit},
            **extras("grok"),
        },
        {
            "id": "claude-code",
            "name": "Claude Code",
            "status": status_of("claude-code"),
            "protocol": "anthropic",
            "instruction_key": "agent.guide.claude_code",
            "instruction_key_note": "agent.guide.claude_code.note",
            "instruction_args": {
                "base": _origin(),
                "key": key,
                "model": alias,
                "budget": str(agent_output_budget()),
            },
            "instructions": (
                "Claude Code uses Anthropic /v1/messages. Point ANTHROPIC_BASE_URL at the "
                "origin with no trailing slash and no /v1 suffix (CodeG/Claude CLI append "
                "/v1/messages?beta=true). The gateway translates to Chat Completions, queues "
                "one completion at a time, and folds extra system turns to the front so Qwen "
                "will accept Claude Code's prompt layout."
            ),
            "verification": verification("claude-code", status_of("claude-code")),
            "config_snippet": (
                f"export ANTHROPIC_BASE_URL={_origin()}\n"
                f"export ANTHROPIC_API_KEY={key}\n"
                f"export ANTHROPIC_MODEL={alias}\n"
                f"export CLAUDE_CODE_MAX_OUTPUT_TOKENS={agent_output_budget()}"
            ),
            "config": {"base_url": _origin(), "api_key": key, "model": alias,
                       "context_window": context_window, "max_output_tokens": output_limit},
            **extras("claude-code"),
        },
    ]


async def test_connection() -> dict[str, Any]:
    """Real end-to-end test through the gateway: list models + tiny completion."""
    base = _base_url()
    out: dict[str, Any] = {"base_url": base}
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            r = await client.get(base + "/models")
            out["models_ok"] = r.status_code == 200
            out["models"] = [m["id"] for m in r.json().get("data", [])] if out["models_ok"] else []
            t0 = time.perf_counter()
            r2 = await client.post(base + "/chat/completions", json={
                "model": _alias(),
                "messages": [{"role": "user", "content": "Reply with exactly: ok"}],
                "max_tokens": 40, "temperature": 0, "stream": False,
            })
            out["chat_status"] = r2.status_code
            if r2.status_code == 200:
                data = r2.json()
                out["chat_ok"] = True
                out["reply"] = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")[:200]
                out["elapsed_s"] = round(time.perf_counter() - t0, 2)
            else:
                out["chat_ok"] = False
                out["error"] = r2.text[:300]
    except httpx.HTTPError as e:
        out["chat_ok"] = False
        out["error"] = str(e)
    out["ok"] = bool(out.get("models_ok") and out.get("chat_ok"))
    return out
