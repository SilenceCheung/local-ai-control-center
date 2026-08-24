"""Inference Gateway — the stable public entry of the Inference Plane.

Listens on 127.0.0.1:8080 (config api.port) and forwards OpenAI-compatible
requests to the internal runtime port. It is a separate process from the
control backend so that:

- control-plane crashes never take the model API down
- runtime restarts (mode switches) keep the same public URL
- agents see a public alias that follows the Target model (or a locked custom name)

This process is an **agent protocol adapter**, not a chat UI. Grok / Codex /
Cursor / Claude Code dialects are translated to the engine's Chat Completions
before they hit 18080.

Run: .venv/bin/python -m uvicorn backend.gateway:app --host 127.0.0.1 --port 8080
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections import deque
from typing import Any, AsyncIterator
from urllib.parse import unquote

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from backend.compat.anthropic import AnthropicCompatError, AnthropicStreamMapper, chat_to_messages, messages_to_chat
from backend.compat.identity import detect_agent
from backend.compat.responses import (
    ResponsesCompatError,
    chat_to_responses,
    remember_turn,
    responses_to_chat,
)
from backend.compat.sanitize import sanitize_chat_body
from backend.core.config import agent_output_budget
from backend.job_stability import job_kind, looks_like_create_file
from backend.compat.stream import (
    HEARTBEAT_S,
    KEEPALIVE,
    ResponsesStreamMapper,
    map_chat_sse_chunk_to_responses,
    split_sse_frames,
    sse_data_payloads,
)
from backend.core.config import GATEWAY_STATS_PATH, LOGS_DIR, load_config
from backend.core.context_window import (
    ContextWindowExceeded,
    admit_request_context,
    context_capabilities,
    count_chat_tokens,
)
from backend.core.state import pid_alive, read_state
from backend.task_supervisor import TaskSupervisor, TaskSupervisorError

app = FastAPI(title="Local AI Gateway", docs_url=None, redoc_url=None)

_client = httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=5.0))
_chat_lock = asyncio.Lock()
_log = logging.getLogger("localai.gateway")
MAX_QUEUE = max(0, int(os.environ.get("LOCALAI_GATEWAY_MAX_QUEUE", "2")))
PRODUCTION_MAX_TOKENS = max(128, int(os.environ.get("LOCALAI_PRODUCTION_MAX_TOKENS", "4096")))
ARTIFACT_MAX_TOKENS = max(
    PRODUCTION_MAX_TOKENS,
    int(os.environ.get("LOCALAI_ARTIFACT_MAX_TOKENS", "8192")),
)
DEEP_MAX_TOKENS = max(ARTIFACT_MAX_TOKENS, int(os.environ.get("LOCALAI_DEEP_MAX_TOKENS", "16384")))
PRODUCTION_DEADLINE_S = max(30.0, float(os.environ.get("LOCALAI_PRODUCTION_DEADLINE_S", "300")))
ARTIFACT_DEADLINE_S = max(
    PRODUCTION_DEADLINE_S,
    float(os.environ.get("LOCALAI_ARTIFACT_DEADLINE_S", "450")),
)
DEEP_DEADLINE_S = max(ARTIFACT_DEADLINE_S, float(os.environ.get("LOCALAI_DEEP_DEADLINE_S", "900")))
ARTIFACT_PROMOTE_MIN_TOKENS = max(
    PRODUCTION_MAX_TOKENS,
    int(os.environ.get("LOCALAI_ARTIFACT_PROMOTE_MIN_TOKENS", "8192")),
)
BUDGET_NOTICE_MARK = "Local runtime job rules for this turn"
# Default matches the production slot deadline so a serial tool-loop turn is
# not rejected as "queue full" while the previous legal occupant is still
# generating. Override with LOCALAI_GATEWAY_QUEUE_TIMEOUT_S.
QUEUE_TIMEOUT_S = max(1.0, float(os.environ.get(
    "LOCALAI_GATEWAY_QUEUE_TIMEOUT_S", str(int(PRODUCTION_DEADLINE_S)),
)))
RECENT_REQUESTS_MAX = 64
STREAM_COMPLETION_PROBE_S = max(
    0.25, float(os.environ.get("LOCALAI_STREAM_COMPLETION_PROBE_S", "1.0"))
)
AUXILIARY_GRACE_S = max(
    0.0, float(os.environ.get("LOCALAI_AUXILIARY_GRACE_S", "0.15"))
)
STREAM_DRAIN_TIMEOUT_S = max(
    2.0, float(os.environ.get("LOCALAI_STREAM_DRAIN_TIMEOUT_S", "30"))
)
IDEMPOTENCY_TTL_S = max(
    60.0, float(os.environ.get("LOCALAI_IDEMPOTENCY_TTL_S", "1800"))
)
IDEMPOTENCY_MAX_ENTRIES = max(
    1, int(os.environ.get("LOCALAI_IDEMPOTENCY_MAX_ENTRIES", "64"))
)
IDEMPOTENCY_RECORDS_MAX = max(
    IDEMPOTENCY_MAX_ENTRIES,
    int(os.environ.get("LOCALAI_IDEMPOTENCY_RECORDS_MAX", "256")),
)
IDEMPOTENCY_MAX_RESPONSE_BYTES = max(
    1024, int(os.environ.get("LOCALAI_IDEMPOTENCY_MAX_RESPONSE_BYTES", "1048576"))
)
_TERMINAL_FINISH_RE = re.compile(
    rb'"finish_reason"\s*:\s*"(?:stop|length|tool_calls|content_filter)"'
)


class AdmissionRejected(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        retry_after: int = 15,
        code: str = "local_queue_full",
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.code = code


class RequestCancelled(RuntimeError):
    pass


class _EngineLease:
    """Hold `_chat_lock` across a streamed completion, not just the POST.

    dflash/mlx_lm is single-slot. CodeG sends a parallel probe while the first
    stream is still prefilling. If the lock is released after headers, the
    second POST hits generate() and mlx_lm maps that exception to HTTP 404,
    which Claude Code shows as HTTP 503 retries.
    """

    def __init__(self, trace: dict[str, Any] | None = None) -> None:
        self.held = False
        self.trace = trace
        self.queued = False

    async def acquire(self) -> None:
        # Grok Build starts a tiny title/auxiliary stream and its full agent
        # turn concurrently.  If the 100-token helper wins the single MLX
        # slot, the client waits on the queued main turn and stops consuming
        # the helper stream: a cross-layer deadlock.  Give only this narrowly
        # identified auxiliary request a short grace period so the real turn
        # can claim the engine first.
        if (
            self.trace is not None
            and self.trace.get("agent") == "grok"
            and int(self.trace.get("max_tokens") or 0) <= 100
            and int(self.trace.get("tool_count") or 0) <= 1
            and int(self.trace.get("request_bytes") or 0) < 8_192
        ):
            self.trace["scheduler_class"] = "auxiliary"
            await asyncio.sleep(AUXILIARY_GRACE_S)
        elif self.trace is not None:
            self.trace["scheduler_class"] = "interactive"
        queue = stats["scheduler"]
        if _chat_lock.locked():
            if int(queue["waiting"]) >= MAX_QUEUE:
                queue["rejected_total"] += 1
                queue["last_reject_code"] = "local_queue_full"
                raise AdmissionRejected(
                    f"The local inference queue is full ({MAX_QUEUE} waiting requests). "
                    "This is concurrency protection; a previous request is still generating.",
                    code="local_queue_full",
                )
            queue["waiting"] += 1
            queue["queued_total"] += 1
            self.queued = True
            _flush_stats()
        t0 = time.perf_counter()
        try:
            deadline = time.monotonic() + _queue_wait_budget_s()
            while True:
                if self.trace is not None and self.trace.get("cancel_requested"):
                    raise RequestCancelled("request cancelled while queued")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    waited = time.perf_counter() - t0
                    queue["timeouts_total"] += 1
                    queue["last_reject_code"] = "local_queue_timeout"
                    raise AdmissionRejected(
                        f"The request waited more than {waited:.0f}s for the local model. "
                        "A previous request is still generating, not a missing model.",
                        retry_after=15,
                        code="local_queue_timeout",
                    )
                try:
                    await asyncio.wait_for(_chat_lock.acquire(), timeout=min(0.25, remaining))
                    if self.trace is not None and self.trace.get("cancel_requested"):
                        _chat_lock.release()
                        raise RequestCancelled("request cancelled while queued")
                    break
                except asyncio.TimeoutError:
                    continue
        finally:
            if self.queued:
                queue["waiting"] = max(0, int(queue["waiting"]) - 1)
                self.queued = False
        self.held = True
        queue_wait_ms = round((time.perf_counter() - t0) * 1000, 2)
        queue["active"] = 1
        queue["last_queue_wait_ms"] = queue_wait_ms
        queue["max_queue_wait_ms"] = max(float(queue["max_queue_wait_ms"]), queue_wait_ms)
        if self.trace is not None:
            self.trace["queue_wait_ms"] = queue_wait_ms
            self.trace["engine_started_at"] = time.time()
            self.trace["status"] = "running"
        _flush_stats()

    def release(self) -> None:
        if self.held:
            self.held = False
            stats["scheduler"]["active"] = 0
            _chat_lock.release()
            _flush_stats()


def normalize_asgi_scope(scope: dict[str, Any]) -> None:
    """Claude Code / CodeG sometimes put `?beta=true` in the path, not the query.

    Uvicorn then looks for a route named `/v1/messages?beta=true` and 404s.
    The client surfaces that as "selected model may not exist". Also collapse
    `//v1/messages` from a trailing slash on ANTHROPIC_BASE_URL.
    """
    path = scope.get("path") or ""
    if not isinstance(path, str):
        path = str(path)
    path = unquote(path)
    qs = scope.get("query_string") or b""
    if isinstance(qs, str):
        qs = qs.encode()
    if "?" in path:
        path, extra = path.split("?", 1)
        extra_b = extra.encode()
        qs = extra_b if not qs else qs + b"&" + extra_b
    if "//" in path:
        path = re.sub(r"/{2,}", "/", path) or "/"
    scope["path"] = path
    scope["raw_path"] = path.encode("utf-8", errors="replace")
    scope["query_string"] = qs


@app.middleware("http")
async def _normalize_agent_paths(request: Request, call_next):  # type: ignore[no-untyped-def]
    if request.scope.get("type") == "http":
        normalize_asgi_scope(request.scope)
    return await call_next(request)

stats: dict[str, Any] = {
    "started_at": time.time(),
    "lifetime_started_at": time.time(),
    "requests_total": 0,
    "requests_active": 0,
    "errors_total": 0,
    "tokens_generated": 0,
    "last_request_at": None,
    "agents_seen": {},
    "scheduler": {
        "capacity": 1,
        "max_queue": MAX_QUEUE,
        "active": 0,
        "waiting": 0,
        "queued_total": 0,
        "rejected_total": 0,
        "timeouts_total": 0,
        "duplicates_total": 0,
        "cancelled_total": 0,
        "context_rejected_total": 0,
        "budget_limited_total": 0,
        "budget_exhausted_total": 0,
        "continuation_required_total": 0,
        "adaptive_promotions_total": 0,
        "context_warning_total": 0,
        "context_critical_total": 0,
        "client_compactions_observed_total": 0,
        "prefix_changes_total": 0,
        "cache_hits_total": 0,
        "cache_misses_total": 0,
        "tool_schema_warning_total": 0,
        "idempotency_replays_total": 0,
        "idempotency_conflicts_total": 0,
        "idempotency_unavailable_total": 0,
        "last_queue_wait_ms": 0.0,
        "max_queue_wait_ms": 0.0,
        "queue_timeout_s": QUEUE_TIMEOUT_S,
        "last_reject_code": None,
        "hard_cancel": False,
        "metal_interrupt": "absent",
    },
    "recent_requests": [],
    # Privacy-safe, bounded session summaries. No prompt or tool output content.
    "sessions": {},
    # Durable fingerprints prevent replay after the memory-only result body is
    # evicted or the gateway restarts. No key, prompt, or response body stored.
    "idempotency_records": {},
}
_inflight: dict[str, dict[str, Any]] = {}
_upstream_start_tasks: dict[str, asyncio.Task[httpx.Response]] = {}
_active_upstreams: dict[str, httpx.Response] = {}
_task_supervisor = TaskSupervisor()
_idempotent_results: dict[str, dict[str, Any]] = {}


def _queue_wait_budget_s() -> float:
    """How long a waiter may sit before local_queue_timeout.

    Floor is QUEUE_TIMEOUT_S (defaults to the production deadline). If the
    current slot occupant still has a later legal deadline, inherit that so a
    serial Agent turn is not rejected while the previous request is allowed
    to finish.
    """
    wait_s = QUEUE_TIMEOUT_S
    now = time.time()
    for row in list(_inflight.values()):
        if row.get("status") != "running":
            continue
        deadline_at = row.get("deadline_at")
        try:
            remaining = float(deadline_at) - now
        except (TypeError, ValueError):
            continue
        if remaining > 0:
            wait_s = max(wait_s, remaining + 1.0)
    return max(1.0, wait_s)


def _restore_persisted_observability() -> None:
    """Keep useful history across a gateway-only restart; reset live state."""
    try:
        with open(GATEWAY_STATS_PATH) as f:
            old = json.load(f)
    except (OSError, json.JSONDecodeError, TypeError):
        return
    if not isinstance(old, dict):
        return
    for key in ("requests_total", "errors_total", "tokens_generated"):
        try:
            stats[key] = max(0, int(old.get(key) or 0))
        except (TypeError, ValueError):
            pass
    stats["lifetime_started_at"] = old.get("lifetime_started_at") or old.get("started_at") or stats["started_at"]
    stats["last_request_at"] = old.get("last_request_at")
    if isinstance(old.get("agents_seen"), dict):
        stats["agents_seen"] = old["agents_seen"]
    if isinstance(old.get("recent_requests"), list):
        stats["recent_requests"] = old["recent_requests"][-RECENT_REQUESTS_MAX:]
    old_scheduler = old.get("scheduler") if isinstance(old.get("scheduler"), dict) else {}
    for key in (
        "queued_total", "rejected_total", "timeouts_total", "duplicates_total",
        "cancelled_total", "context_rejected_total", "budget_limited_total",
        "budget_exhausted_total", "continuation_required_total",
        "adaptive_promotions_total", "context_warning_total",
        "context_critical_total", "client_compactions_observed_total",
        "prefix_changes_total", "cache_hits_total", "cache_misses_total",
        "tool_schema_warning_total",
        "idempotency_replays_total", "idempotency_conflicts_total",
        "idempotency_unavailable_total",
    ):
        try:
            stats["scheduler"][key] = max(0, int(old_scheduler.get(key) or 0))
        except (TypeError, ValueError):
            pass
    policy = load_config().get("agent_runtime") or {}
    try:
        ttl_s = max(60, int(policy.get("session_state_ttl_s") or 86400))
        max_entries = max(1, int(policy.get("session_state_max_entries") or 128))
    except (TypeError, ValueError):
        ttl_s, max_entries = 86400, 128
    now = time.time()
    old_sessions = old.get("sessions") if isinstance(old.get("sessions"), dict) else {}

    def last_seen(value: dict[str, Any]) -> float:
        try:
            return float(value.get("last_seen_at") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    valid = [
        (str(key), value) for key, value in old_sessions.items()
        if isinstance(value, dict)
        and now - last_seen(value) <= ttl_s
    ]
    valid.sort(key=lambda row: last_seen(row[1]), reverse=True)
    stats["sessions"] = dict(valid[:max_entries])
    old_records = old.get("idempotency_records") if isinstance(old.get("idempotency_records"), dict) else {}
    records: list[tuple[str, dict[str, Any]]] = []
    for key, value in old_records.items():
        if not isinstance(value, dict):
            continue
        try:
            expires_at = float(value.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            continue
        if expires_at > now:
            records.append((str(key), value))
    records.sort(key=lambda row: float(row[1].get("completed_at") or 0.0), reverse=True)
    stats["idempotency_records"] = dict(records[:IDEMPOTENCY_RECORDS_MAX])
    for key in ("last_queue_wait_ms", "max_queue_wait_ms"):
        try:
            stats["scheduler"][key] = max(0.0, float(old_scheduler.get(key) or 0.0))
        except (TypeError, ValueError):
            pass


_restore_persisted_observability()


def _note_agent(request: Request) -> str:
    name = detect_agent(
        user_agent=request.headers.get("user-agent", ""),
        referer=request.headers.get("http-referer", "") or request.headers.get("referer", ""),
        title=request.headers.get("x-title", ""),
        extra=[request.headers.get("anthropic-version", "")],
    )
    if name:
        stats["agents_seen"][name] = time.time()
        return name
    return "unknown"


def _safe_fingerprint(value: Any) -> str:
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        raw = repr(type(value))
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _request_shape(body: dict[str, Any], chat: dict[str, Any]) -> dict[str, Any]:
    messages = chat.get("messages") if isinstance(chat.get("messages"), list) else []
    tools = chat.get("tools") if isinstance(chat.get("tools"), list) else []
    system_prefix = [
        m for m in messages
        if isinstance(m, dict) and m.get("role") == "system"
    ]
    serialized = json.dumps(body, ensure_ascii=False, default=str)
    return {
        "request_bytes": len(serialized.encode("utf-8")),
        "estimated_input_tokens": max(1, len(serialized) // 4),
        "message_count": len(messages),
        "tool_count": len(tools),
        "tool_schema_bytes": len(json.dumps(tools, ensure_ascii=False, default=str).encode("utf-8")),
        "prompt_fingerprint": _safe_fingerprint(messages),
        "system_fingerprint": _safe_fingerprint(system_prefix),
        "prefix_fingerprint": _safe_fingerprint({"system": system_prefix, "tools": tools}),
    }


def _new_trace(
    request: Request,
    *,
    dialect: str,
    body: dict[str, Any],
    chat: dict[str, Any],
) -> dict[str, Any]:
    trace: dict[str, Any] = {
        "request_id": f"req_{uuid.uuid4().hex[:16]}",
        "agent": _note_agent(request),
        "dialect": dialect,
        "submitted_at": time.time(),
        "status": "queued",
        "stream": bool(chat.get("stream")),
        "max_tokens": chat.get("max_tokens"),
        "queue_wait_ms": None,
        "gateway_ttft_ms": None,
        "total_ms": None,
    }
    trace.update(_request_shape(body, chat))
    tool_bytes = int(trace.get("tool_schema_bytes") or 0)
    trace["tool_schema_pressure"] = (
        "high" if tool_bytes >= 65536 else "warning" if tool_bytes >= 32768 else "normal"
    )
    if trace["tool_schema_pressure"] != "normal":
        stats["scheduler"]["tool_schema_warning_total"] = int(
            stats["scheduler"].get("tool_schema_warning_total") or 0
        ) + 1
    # Agent protocols do not share a portable session id. This contract hash
    # remains stable across history growth and client-side compaction while
    # retaining no prompt content. A caller-provided id wins when available.
    explicit_session = request.headers.get("x-localai-session-id")
    trace["session_fingerprint"] = _safe_fingerprint({
        "explicit": explicit_session or None,
        "agent": trace["agent"],
        "dialect": dialect,
        "model": chat.get("model"),
        "system": trace.get("system_fingerprint"),
    })
    sessions = stats.get("sessions") if isinstance(stats.get("sessions"), dict) else {}
    previous = sessions.get(str(trace.get("session_fingerprint") or ""))
    if isinstance(previous, dict):
        trace["session_turn"] = int(previous.get("turn_count") or 0) + 1
        trace["previous_input_tokens"] = previous.get("last_input_tokens")
        trace["prefix_changed"] = (
            bool(previous.get("last_prefix_fingerprint"))
            and previous.get("last_prefix_fingerprint") != trace.get("prefix_fingerprint")
        )
    else:
        trace["session_turn"] = 1
        trace["prefix_changed"] = False
    trace["request_fingerprint"] = _safe_fingerprint({
        "agent": trace["agent"],
        "dialect": dialect,
        "model": chat.get("model"),
        "messages": chat.get("messages"),
        "tools": chat.get("tools"),
        "tool_choice": chat.get("tool_choice"),
    })
    explicit_task = request.headers.get("x-localai-task-id")
    if isinstance(explicit_task, str) and explicit_task.strip():
        trace["task_id"] = explicit_task.strip()
    idempotency_key = request.headers.get("x-localai-idempotency-key")
    if isinstance(idempotency_key, str) and idempotency_key.strip():
        trace["idempotency_key_fingerprint"] = _safe_fingerprint({
            "agent": trace["agent"],
            "dialect": dialect,
            "key": idempotency_key.strip(),
        })
    _inflight[trace["request_id"]] = trace
    return trace


def _drop_unstarted_trace(trace: dict[str, Any]) -> None:
    _inflight.pop(str(trace.get("request_id") or ""), None)


def _idempotency_error(
    trace: dict[str, Any], *, code: str, message: str, status_code: int = 409,
    original_request_id: Any = None,
) -> JSONResponse:
    trace["status"] = "rejected"
    trace["error_type"] = code
    trace["turn_outcome"] = "rejected"
    trace["continuation_required"] = False
    _drop_unstarted_trace(trace)
    headers = _trace_headers(trace)
    if original_request_id:
        headers["X-LocalAI-Original-Request-ID"] = str(original_request_id)
    return JSONResponse(status_code=status_code, headers=headers, content={"error": {
        "type": "local_idempotency_error",
        "code": code,
        "message": message,
        "original_request_id": original_request_id,
        "task_id": trace.get("task_id"),
    }})


def _prune_idempotent_results() -> None:
    now = time.time()
    expired = [key for key, row in _idempotent_results.items()
               if float(row.get("expires_at") or 0) <= now]
    for key in expired:
        _idempotent_results.pop(key, None)
    while len(_idempotent_results) > IDEMPOTENCY_MAX_ENTRIES:
        oldest = min(
            _idempotent_results,
            key=lambda key: float(_idempotent_results[key].get("created_at") or 0),
        )
        _idempotent_results.pop(oldest, None)


def _prune_idempotency_records() -> None:
    records = stats.setdefault("idempotency_records", {})
    if not isinstance(records, dict):
        records = {}
        stats["idempotency_records"] = records
    now = time.time()
    expired = [key for key, row in records.items()
               if not isinstance(row, dict) or float(row.get("expires_at") or 0) <= now]
    for key in expired:
        records.pop(key, None)
    while len(records) > IDEMPOTENCY_RECORDS_MAX:
        oldest = min(
            records,
            key=lambda key: float((records.get(key) or {}).get("completed_at") or 0),
        )
        records.pop(oldest, None)


def _idempotent_preflight(trace: dict[str, Any]) -> JSONResponse | None:
    """Replay opt-in non-stream responses without running the model twice.

    Response bodies are memory-only and expire quickly.  The durable stats keep
    only request/result fingerprints; after a gateway restart the request is
    rejected as ``result_unavailable`` instead of being executed twice.
    """
    key = str(trace.get("idempotency_key_fingerprint") or "")
    if not key:
        return None
    if trace.get("stream"):
        return _idempotency_error(
            trace,
            code="idempotency_stream_not_supported",
            status_code=400,
            message=(
                "X-LocalAI-Idempotency-Key currently supports non-stream requests only. "
                "Use X-LocalAI-Task-ID and checkpoints for resumable streams."
            ),
        )
    for request_id, row in _inflight.items():
        if request_id == trace.get("request_id"):
            continue
        if row.get("idempotency_key_fingerprint") != key:
            continue
        if row.get("request_fingerprint") != trace.get("request_fingerprint"):
            stats["scheduler"]["idempotency_conflicts_total"] += 1
            return _idempotency_error(
                trace, code="idempotency_key_conflict",
                message="The idempotency key is already attached to a different request.",
                original_request_id=row.get("request_id"),
            )
        return _idempotency_error(
            trace, code="idempotency_request_in_progress",
            message="The idempotent request is still queued or running.",
            original_request_id=row.get("request_id"),
        )
    _prune_idempotent_results()
    cached = _idempotent_results.get(key)
    if isinstance(cached, dict):
        if cached.get("request_fingerprint") != trace.get("request_fingerprint"):
            stats["scheduler"]["idempotency_conflicts_total"] += 1
            return _idempotency_error(
                trace, code="idempotency_key_conflict",
                message="The idempotency key is already attached to a different request.",
                original_request_id=cached.get("request_id"),
            )
        stats["scheduler"]["idempotency_replays_total"] += 1
        trace["idempotent_replay"] = True
        _drop_unstarted_trace(trace)
        headers = dict(cached.get("headers") or {})
        headers.update(_trace_headers(trace))
        headers["X-LocalAI-Idempotent-Replay"] = "true"
        headers["X-LocalAI-Original-Request-ID"] = str(cached.get("request_id") or "")
        return JSONResponse(
            status_code=int(cached.get("status_code") or 200),
            content=cached.get("content"), headers=headers,
        )
    # A durable fingerprint without an in-memory body means the gateway was
    # restarted or the bounded replay cache evicted the result. Do not execute
    # a potentially side-effecting turn again.
    _prune_idempotency_records()
    record = (stats.get("idempotency_records") or {}).get(key)
    if isinstance(record, dict):
        row = record
        if row.get("request_fingerprint") != trace.get("request_fingerprint"):
            stats["scheduler"]["idempotency_conflicts_total"] += 1
            return _idempotency_error(
                trace, code="idempotency_key_conflict",
                message="The idempotency key is already attached to a different request.",
                original_request_id=row.get("request_id"),
            )
        stats["scheduler"]["idempotency_unavailable_total"] += 1
        return _idempotency_error(
            trace, code="idempotency_result_unavailable",
            message=(
                "This request already finished but its memory-only response was evicted or the "
                "gateway restarted. Inspect the task ledger/checkpoints instead of rerunning it."
            ),
            original_request_id=row.get("request_id"),
        )
    return None


def _remember_idempotent_json(
    trace: dict[str, Any], content: Any, *, status_code: int = 200,
) -> None:
    key = str(trace.get("idempotency_key_fingerprint") or "")
    if not key or status_code >= 400:
        return
    try:
        encoded = json.dumps(content, ensure_ascii=False, default=str).encode("utf-8")
    except (TypeError, ValueError):
        return
    records = stats.setdefault("idempotency_records", {})
    if not isinstance(records, dict):
        records = {}
        stats["idempotency_records"] = records
    records[key] = {
        "request_id": trace.get("request_id"),
        "request_fingerprint": trace.get("request_fingerprint"),
        "task_id": trace.get("task_id"),
        "completed_at": time.time(),
        "expires_at": time.time() + IDEMPOTENCY_TTL_S,
    }
    _prune_idempotency_records()
    if len(encoded) > IDEMPOTENCY_MAX_RESPONSE_BYTES:
        trace["idempotency_result_cached"] = False
        trace["idempotency_result_reason"] = "response_too_large"
        _flush_stats()
        return
    _idempotent_results[key] = {
        "request_id": trace.get("request_id"),
        "request_fingerprint": trace.get("request_fingerprint"),
        "status_code": status_code,
        "content": content,
        "headers": _trace_headers(trace),
        "created_at": time.time(),
        "expires_at": time.time() + IDEMPOTENCY_TTL_S,
    }
    trace["idempotency_result_cached"] = True
    _prune_idempotent_results()
    _flush_stats()


def _attach_task_or_reject(trace: dict[str, Any]) -> JSONResponse | None:
    """Attach an opt-in task before inference starts.

    Existing clients remain unaffected because no task is created without the
    explicit header.  Invalid/terminal task contracts fail before occupying
    the single MLX slot.
    """
    task_id = trace.get("task_id")
    if not task_id:
        return None
    try:
        task = _task_supervisor.attach_request(str(task_id), trace)
    except TaskSupervisorError as exc:
        trace["status"] = "rejected"
        trace["error_type"] = "task_contract_error"
        trace["turn_outcome"] = "rejected"
        trace["continuation_required"] = False
        _inflight.pop(str(trace.get("request_id") or ""), None)
        return JSONResponse(status_code=409, content={"error": {
            "message": str(exc),
            "type": "local_task_error",
            "code": "task_contract_error",
            "task_id": task_id,
        }}, headers=_trace_headers(trace))
    trace["task_state"] = task.get("state")
    trace["task_revision"] = task.get("revision")
    return None


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            text = item.get("text") or item.get("content")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _user_text(chat: dict[str, Any]) -> str:
    messages = chat.get("messages") if isinstance(chat.get("messages"), list) else []
    chunks = [
        _message_text(row)
        for row in messages
        if isinstance(row, dict) and row.get("role") == "user"
    ]
    return "\n".join(chunk for chunk in chunks if chunk)


def _looks_like_artifact(chat: dict[str, Any]) -> bool:
    return looks_like_create_file(_user_text(chat))


def _should_promote_artifact(chat: dict[str, Any], requested_n: int) -> bool:
    """Promote large create-file turns. HTML is one instance, not the class.

    High tool_count alone is not enough — every Claude Code turn ships ~40 tools.
    Ordinary edit-in-repo stays on the production cap.
    """
    _production, _artifact, _deep, promote_min = _token_caps()
    if requested_n < promote_min:
        return False
    return _looks_like_artifact(chat)


def _recent_budget_exhaustion(trace: dict[str, Any], *, window_s: float | None = None) -> bool:
    """Detect a recent truncated turn from the same Agent contract.

    A single-slot local runtime should keep ordinary turns bounded, but
    repeatedly clipping the same Agent at 4096 tokens is slower and less
    reliable than promoting the retry once.  Agent + dialect + stable prefix
    identifies the contract without retaining prompts or introducing a
    user-visible session identifier.
    """
    agent = str(trace.get("agent") or "")
    dialect = str(trace.get("dialect") or "")
    session = str(trace.get("session_fingerprint") or "")
    prefix = str(trace.get("prefix_fingerprint") or "")
    if not agent or agent == "unknown" or not dialect or not session:
        return False
    if window_s is None:
        try:
            window_s = float(
                (load_config().get("agent_runtime") or {}).get("budget_escalation_window_s")
                or 1800
            )
        except (TypeError, ValueError):
            window_s = 1800.0
    cutoff = time.time() - max(1.0, float(window_s))
    recent = stats.get("recent_requests")
    if not isinstance(recent, list):
        return False
    for row in reversed(recent):
        if not isinstance(row, dict):
            continue
        completed = float(row.get("completed_at") or row.get("submitted_at") or 0.0)
        if completed and completed < cutoff:
            break
        if (
            row.get("finish_class") == "budget_exhausted"
            and str(row.get("agent") or "") == agent
            and str(row.get("dialect") or "") == dialect
            and (
                str(row.get("session_fingerprint") or "") == session
                or (
                    not row.get("session_fingerprint")
                    and str(row.get("prefix_fingerprint") or "") == prefix
                )
            )
        ):
            return True
    return False


def _budget_notice(requested_n: int, effective: int) -> str:
    return (
        f"{BUDGET_NOTICE_MARK}: output budget is {effective} tokens "
        f"(client asked {requested_n}; the gateway clipped it). "
        "Create or edit files with Write/Edit tools. Do not dump a full artifact only in chat. "
        "An empty-directory glob like *.html or *.py with zsh nomatch means no file exists yet — "
        "that is not a failure; write the file next. "
        "If you cannot finish, land one complete minimal file this turn and continue next turn."
    )


def _inject_budget_notice(chat: dict[str, Any], requested_n: int, effective: int) -> bool:
    notice = _budget_notice(requested_n, effective)
    messages = chat.get("messages")
    if not isinstance(messages, list):
        chat["messages"] = [{"role": "system", "content": notice}]
        return True
    for row in messages:
        if not isinstance(row, dict) or row.get("role") != "system":
            continue
        content = row.get("content")
        if isinstance(content, str):
            if BUDGET_NOTICE_MARK in content:
                return False
            row["content"] = notice + "\n\n" + content
            return True
        if isinstance(content, list):
            blob = _message_text(row)
            if BUDGET_NOTICE_MARK in blob:
                return False
            content.insert(0, {"type": "text", "text": notice})
            return True
    messages.insert(0, {"role": "system", "content": notice})
    return True


def _token_caps() -> tuple[int, int, int, int]:
    """production, artifact, deep, promote_min — artifact follows Settings knob."""
    budget = agent_output_budget()
    production = max(128, int(os.environ.get("LOCALAI_PRODUCTION_MAX_TOKENS", "4096")))
    production = min(production, budget)
    artifact = max(production, budget)
    deep = max(artifact, int(os.environ.get("LOCALAI_DEEP_MAX_TOKENS", "16384")))
    promote_min = max(
        production,
        int(os.environ.get("LOCALAI_ARTIFACT_PROMOTE_MIN_TOKENS", "8192")),
    )
    return production, artifact, deep, promote_min


def _profile_caps(profile: str) -> tuple[int, float]:
    production, artifact, deep, _promote = _token_caps()
    if profile == "deep":
        return deep, DEEP_DEADLINE_S
    if profile == "artifact":
        return artifact, ARTIFACT_DEADLINE_S
    return production, PRODUCTION_DEADLINE_S


def _apply_request_policy(request: Request, chat: dict[str, Any], trace: dict[str, Any]) -> None:
    """Bound agent turns so one retry cannot monopolize the single MLX slot."""
    raw_profile = request.headers.get("x-localai-profile")
    requested_profile = raw_profile.strip().lower() if isinstance(raw_profile, str) and raw_profile.strip() else None
    promote_reason: str | None = None
    if requested_profile == "deep":
        profile = "deep"
    elif requested_profile == "artifact":
        profile = "artifact"
    elif requested_profile == "production":
        profile = "production"
    else:
        profile = "production"
        requested = chat.get("max_tokens")
        production, _artifact, _deep, _promote = _token_caps()
        requested_n = requested if isinstance(requested, int) and requested > 0 else production
        if _should_promote_artifact(chat, requested_n):
            profile = "artifact"
            promote_reason = "requested_budget"
        elif chat.get("tools") and requested_n > production and _recent_budget_exhaustion(trace):
            profile = "artifact"
            promote_reason = "prior_budget_exhausted"
    cap, deadline_s = _profile_caps(profile)
    requested = chat.get("max_tokens")
    requested_n = requested if isinstance(requested, int) and requested > 0 else cap
    effective = min(requested_n, cap)
    chat["max_tokens"] = effective
    clipped = effective < requested_n
    if clipped:
        stats["scheduler"]["budget_limited_total"] += 1
        _inject_budget_notice(chat, requested_n, effective)
    # Tool loops need fast, visible actions. Deep reasoning remains an explicit
    # opt-in profile for tool-free analysis instead of a global agent default.
    if profile != "deep" and chat.get("tools"):
        kwargs = chat.get("chat_template_kwargs")
        safe_kwargs = dict(kwargs) if isinstance(kwargs, dict) else {}
        safe_kwargs["enable_thinking"] = False
        chat["chat_template_kwargs"] = safe_kwargs
    trace.update({
        "profile": profile,
        "job_kind": job_kind(_user_text(chat)),
        "requested_max_tokens": requested,
        "effective_max_tokens": effective,
        "budget_clipped": clipped,
        "promote_reason": promote_reason,
        "deadline_s": deadline_s,
        "deadline_at": time.time() + deadline_s,
        "thinking_enabled": (
            chat.get("chat_template_kwargs", {}).get("enable_thinking")
            if isinstance(chat.get("chat_template_kwargs"), dict) else None
        ),
    })
    if promote_reason:
        stats["scheduler"]["adaptive_promotions_total"] = int(
            stats["scheduler"].get("adaptive_promotions_total") or 0
        ) + 1
    trace["request_fingerprint"] = _safe_fingerprint({
        "base": trace.get("request_fingerprint"),
        "profile": profile,
        "max_tokens": effective,
        "thinking": trace.get("thinking_enabled"),
    })


def _choice_finish_reason(payload: dict[str, Any] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    finish = first.get("finish_reason")
    return str(finish) if finish else None


def _finish_class(trace: dict[str, Any], status: str, error_type: str | None) -> str:
    if status == "cancelled" or error_type == "cancelled":
        return "cancelled"
    if status == "rejected" or error_type in {
        "duplicate_inflight", "local_queue_full", "local_queue_timeout",
    }:
        return "rejected"
    if str(trace.get("finish_reason") or "") == "length":
        return "budget_exhausted"
    if status == "error":
        return "error"
    return "completed"


def _turn_outcome(trace: dict[str, Any], finish_class: str) -> tuple[str, bool]:
    """Return task-aware turn semantics without pretending to know task success."""
    if finish_class == "budget_exhausted":
        return "incomplete", True
    if finish_class in {"cancelled", "rejected", "error"}:
        return finish_class, False
    if str(trace.get("finish_reason") or "") == "tool_calls":
        return "tool_required", True
    if str(trace.get("finish_reason") or "") == "stop":
        return "final_candidate", False
    return "completed_unknown", False


def _update_session_summary(trace: dict[str, Any]) -> None:
    key = str(trace.get("session_fingerprint") or "")
    if not key:
        return
    sessions = stats.setdefault("sessions", {})
    if not isinstance(sessions, dict):
        sessions = {}
        stats["sessions"] = sessions
    previous = sessions.get(key) if isinstance(sessions.get(key), dict) else {}
    outcome = str(trace.get("turn_outcome") or "completed_unknown")
    exhausted = int(previous.get("consecutive_budget_exhaustions") or 0)
    if outcome == "incomplete":
        exhausted += 1
    elif outcome == "final_candidate":
        exhausted = 0
    sessions[key] = {
        "agent": trace.get("agent"),
        "dialect": trace.get("dialect"),
        "turn_count": int(previous.get("turn_count") or 0) + 1,
        "last_seen_at": trace.get("completed_at"),
        "last_request_id": trace.get("request_id"),
        "last_input_tokens": trace.get("input_tokens"),
        "last_context_pressure": trace.get("context_pressure"),
        "last_prefix_fingerprint": trace.get("prefix_fingerprint"),
        "last_cache_status": trace.get("cache_status"),
        "last_turn_outcome": outcome,
        "consecutive_budget_exhaustions": exhausted,
        "client_compactions_observed": int(previous.get("client_compactions_observed") or 0)
        + (1 if trace.get("client_compaction_observed") else 0),
    }
    policy = load_config().get("agent_runtime") or {}
    try:
        limit = max(1, int(policy.get("session_state_max_entries") or 128))
    except (TypeError, ValueError):
        limit = 128
    if len(sessions) > limit:
        oldest = min(
            sessions,
            key=lambda item: float((sessions.get(item) or {}).get("last_seen_at") or 0.0),
        )
        sessions.pop(oldest, None)


async def _duplicate_response(trace: dict[str, Any]) -> JSONResponse | None:
    duplicate = next((
        row for request_id, row in _inflight.items()
        if request_id != trace["request_id"]
        and row.get("request_fingerprint") == trace.get("request_fingerprint")
        and row.get("status") in {"queued", "running"}
    ), None)
    if duplicate is None:
        return None
    stats["scheduler"]["duplicates_total"] += 1
    stats["scheduler"]["last_reject_code"] = "duplicate_inflight"
    trace["duplicate_of"] = duplicate.get("request_id")
    await _finish_trace(trace, status="rejected", error_type="duplicate_inflight")
    return JSONResponse(
        status_code=409,
        headers={"Retry-After": "2", **_trace_headers(trace)},
        content={"error": {
            "message": "An identical local request is already queued or running.",
            "type": "local_admission_error",
            "code": "duplicate_inflight",
            "request_id": duplicate.get("request_id"),
        }},
    )


async def _engine_last_request() -> dict[str, Any]:
    try:
        r = await _client.get(_upstream_base() + "/metrics", timeout=1.5)
        if r.status_code == 200:
            payload = r.json()
            current = payload.get("current_request") if isinstance(payload, dict) else None
            last = payload.get("last_request") if isinstance(payload, dict) else None
            source = current if isinstance(current, dict) and current else last
            if isinstance(source, dict):
                return {
                    "metrics_source": "current" if source is current else "last",
                    "engine_request_id": source.get("request_id"),
                    "prompt_tokens": source.get("prompt_tokens"),
                    "prefill_tokens_physical": source.get("prefill_tokens_physical"),
                    "prefill_tokens_restored": source.get("prefill_tokens_restored"),
                    "cache_status": source.get("cache_status"),
                    "cache_hit_tokens": source.get("cache_hit_tokens"),
                    "prefill_ms": round(float(source.get("prefill_s") or 0) * 1000, 2),
                    "engine_ttft_ms": round(float(source.get("ttft_s") or 0) * 1000, 2),
                    "decode_ms": round(float(source.get("decode_s") or 0) * 1000, 2),
                    "decode_tok_s": source.get("decode_tok_s"),
                    "acceptance_rate": source.get("acceptance_rate"),
                    "generated_tokens": source.get("generated_tokens"),
                    "finish_reason": source.get("finish_reason"),
                    "mode_used": source.get("mode_used"),
                }
    except (httpx.HTTPError, ValueError, TypeError):
        pass
    return {}


async def _finish_trace(
    trace: dict[str, Any] | None,
    *,
    status: str,
    error_type: str | None = None,
) -> None:
    if trace is None:
        return
    if trace.get("trace_finalized"):
        return
    trace["trace_finalized"] = True
    prior_finish = trace.get("finish_reason")
    if trace.get("engine_started_at"):
        metrics = await _engine_last_request()
        if prior_finish and not metrics.get("finish_reason"):
            metrics["finish_reason"] = prior_finish
        trace.update(metrics)
    trace["status"] = status
    trace["completed_at"] = time.time()
    trace["total_ms"] = round((trace["completed_at"] - trace["submitted_at"]) * 1000, 2)
    if error_type:
        trace["error_type"] = error_type
    finish_class = _finish_class(trace, status, error_type)
    trace["finish_class"] = finish_class
    outcome, continuation_required = _turn_outcome(trace, finish_class)
    trace["turn_outcome"] = outcome
    trace["continuation_required"] = continuation_required
    if finish_class == "budget_exhausted":
        stats["scheduler"]["budget_exhausted_total"] = int(
            stats["scheduler"].get("budget_exhausted_total") or 0
        ) + 1
    if continuation_required:
        stats["scheduler"]["continuation_required_total"] = int(
            stats["scheduler"].get("continuation_required_total") or 0
        ) + 1
    if trace.get("prefix_changed"):
        stats["scheduler"]["prefix_changes_total"] = int(
            stats["scheduler"].get("prefix_changes_total") or 0
        ) + 1
    cache_status = str(trace.get("cache_status") or "").lower()
    if "hit" in cache_status or "restored" in cache_status:
        stats["scheduler"]["cache_hits_total"] = int(
            stats["scheduler"].get("cache_hits_total") or 0
        ) + 1
    elif cache_status and any(word in cache_status for word in ("miss", "cold", "evict")):
        stats["scheduler"]["cache_misses_total"] = int(
            stats["scheduler"].get("cache_misses_total") or 0
        ) + 1
    task_id = trace.get("task_id")
    if task_id:
        try:
            task = _task_supervisor.finish_turn(str(task_id), trace)
            trace["task_state"] = task.get("state")
            trace["task_revision"] = task.get("revision")
            trace["task_completion_verified"] = bool(task.get("completion_verified"))
        except TaskSupervisorError as exc:
            # Observability must never turn a valid model response into a 5xx.
            trace["task_supervisor_error"] = str(exc)
    _update_session_summary(trace)
    recent = deque(stats.get("recent_requests") or [], maxlen=RECENT_REQUESTS_MAX)
    recent.append(trace)
    stats["recent_requests"] = list(recent)
    request_id = str(trace.get("request_id") or "")
    _inflight.pop(request_id, None)
    _active_upstreams.pop(request_id, None)
    _flush_stats()


async def _admit_context_or_reject(
    chat: dict[str, Any], trace: dict[str, Any],
) -> JSONResponse | None:
    """Apply the active model/runtime context limit before taking the MLX slot."""
    try:
        details = admit_request_context(chat)
    except ContextWindowExceeded as exc:
        details = exc.details
        recommended = int(
            details.get("recommended_context_tokens")
            or details["effective_context_tokens"]
        )
        trace.update({
            "input_tokens": details["input_tokens"],
            "estimated_input_tokens": details["input_tokens"],
            "token_count_method": details["count_method"],
            "effective_context_tokens": details["effective_context_tokens"],
            "context_required_tokens": details["required_tokens"],
            "history_truncated": False,
            "recommended_context_tokens": recommended,
            "compaction_trigger_tokens": details.get("compaction_trigger_tokens")
            or max(1, recommended * 75 // 100),
            "context_usage_ratio": details.get("context_usage_ratio")
            or round(int(details["input_tokens"]) / max(1, recommended), 4),
            "context_pressure": details.get("context_pressure") or "critical",
            "compaction_recommended": details.get("compaction_recommended", True),
        })
        stats["scheduler"]["context_rejected_total"] = int(
            stats["scheduler"].get("context_rejected_total") or 0
        ) + 1
        stats["scheduler"]["last_reject_code"] = "context_length_exceeded"
        await _finish_trace(
            trace, status="rejected", error_type="context_length_exceeded",
        )
        message = str(exc)
        if str(trace.get("dialect") or "").startswith("anthropic"):
            content: dict[str, Any] = {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": message,
                    "code": "context_length_exceeded",
                    "details": details,
                },
            }
        else:
            content = {"error": {
                "type": "invalid_request_error",
                "message": message,
                "code": "context_length_exceeded",
                "details": details,
            }}
        return JSONResponse(status_code=400, content=content, headers=_trace_headers(trace))
    trace.update({
        "input_tokens": details["input_tokens"],
        "estimated_input_tokens": details["input_tokens"],
        "token_count_method": details["count_method"],
        "effective_context_tokens": details["effective_context_tokens"],
        "context_required_tokens": details["required_tokens"],
        "history_truncated": False,
        "recommended_context_tokens": details["recommended_context_tokens"],
        "compaction_trigger_tokens": details["compaction_trigger_tokens"],
        "context_usage_ratio": details["context_usage_ratio"],
        "context_pressure": details["context_pressure"],
        "compaction_recommended": details["compaction_recommended"],
    })
    previous_input = trace.get("previous_input_tokens")
    try:
        trace["context_delta_tokens"] = int(details["input_tokens"]) - int(previous_input)
        trace["client_compaction_observed"] = (
            int(previous_input) >= 4096
            and int(details["input_tokens"]) <= int(previous_input) * 0.7
        )
    except (TypeError, ValueError):
        trace["context_delta_tokens"] = None
        trace["client_compaction_observed"] = False
    pressure = str(details["context_pressure"])
    if pressure == "warning":
        stats["scheduler"]["context_warning_total"] = int(
            stats["scheduler"].get("context_warning_total") or 0
        ) + 1
    elif pressure == "critical":
        stats["scheduler"]["context_critical_total"] = int(
            stats["scheduler"].get("context_critical_total") or 0
        ) + 1
    if trace.get("client_compaction_observed"):
        stats["scheduler"]["client_compactions_observed_total"] = int(
            stats["scheduler"].get("client_compactions_observed_total") or 0
        ) + 1
    return None


def _queue_error(exc: AdmissionRejected, trace: dict[str, Any] | None = None) -> JSONResponse:
    code = getattr(exc, "code", None) or "local_queue_full"
    reason = "wait_timeout" if code == "local_queue_timeout" else "concurrency_limit"
    if trace is not None:
        trace["status"] = "rejected"
        trace["error_type"] = code
        trace["queue_reason"] = reason
    stats["scheduler"]["last_reject_code"] = code
    dialect = str((trace or {}).get("dialect") or "")
    message = str(exc)
    if dialect.startswith("anthropic"):
        # Claude Code maps many 4xx bodies to "model does not exist".
        # Keep Anthropic's error envelope and say this is a queue limit.
        content: dict[str, Any] = {
            "type": "error",
            "error": {
                "type": "rate_limit_error",
                "message": (
                    message
                    + " This is a local queue limit, not a missing model."
                ),
                "code": code,
                "reason": reason,
                "retry_after": exc.retry_after,
            },
        }
    else:
        content = {"error": {
            "message": message,
            "type": "rate_limit_error",
            "code": code,
            "reason": reason,
            "retry_after": exc.retry_after,
        }}
    return JSONResponse(
        status_code=429,
        headers={
            "Retry-After": str(exc.retry_after),
            "X-LocalAI-Queue-Reason": code,
            **_trace_headers(trace),
        },
        content=content,
    )


def _cancelled_response(trace: dict[str, Any]) -> JSONResponse:
    deadline = trace.get("cancel_reason") == "deadline"
    return JSONResponse(
        status_code=504 if deadline else 409,
        headers=_trace_headers(trace),
        content={"error": {
            "message": (
                "The local request exceeded its production deadline."
                if deadline else "The local request was cancelled."
            ),
            "type": "local_timeout_error" if deadline else "local_cancelled_error",
            "code": "request_deadline_exceeded" if deadline else "request_cancelled",
            "request_id": trace.get("request_id"),
            "retryable": bool(deadline),
            "recovery": (
                "Retry with X-LocalAI-Profile: artifact or deep only when the job needs it."
                if deadline else "Resume from the last durable file or tool result."
            ),
        }},
    )


def _trace_headers(trace: dict[str, Any] | None) -> dict[str, str]:
    if trace is None:
        return {}
    headers = {"X-LocalAI-Request-ID": str(trace.get("request_id") or "")}
    wait = trace.get("queue_wait_ms")
    if wait is not None:
        headers["X-LocalAI-Queue-Wait-Ms"] = str(wait)
    if trace.get("profile"):
        headers["X-LocalAI-Profile"] = str(trace["profile"])
    if trace.get("effective_max_tokens"):
        headers["X-LocalAI-Max-Tokens"] = str(trace["effective_max_tokens"])
    if trace.get("requested_max_tokens") is not None:
        headers["X-LocalAI-Requested-Max-Tokens"] = str(trace["requested_max_tokens"])
    if trace.get("budget_clipped"):
        headers["X-LocalAI-Budget-Clipped"] = "true"
    if trace.get("promote_reason"):
        headers["X-LocalAI-Promote-Reason"] = str(trace["promote_reason"])
    if trace.get("finish_class"):
        headers["X-LocalAI-Finish-Class"] = str(trace["finish_class"])
    if trace.get("turn_outcome"):
        headers["X-LocalAI-Turn-Outcome"] = str(trace["turn_outcome"])
    if trace.get("continuation_required"):
        headers["X-LocalAI-Continuation-Required"] = "true"
    if trace.get("effective_context_tokens"):
        headers["X-LocalAI-Context-Window"] = str(trace["effective_context_tokens"])
    if trace.get("input_tokens") is not None:
        headers["X-LocalAI-Input-Tokens"] = str(trace["input_tokens"])
    if trace.get("recommended_context_tokens"):
        headers["X-LocalAI-Recommended-Context"] = str(
            trace["recommended_context_tokens"]
        )
    if trace.get("compaction_trigger_tokens"):
        headers["X-LocalAI-Compaction-Threshold"] = str(
            trace["compaction_trigger_tokens"]
        )
    if trace.get("context_usage_ratio") is not None:
        headers["X-LocalAI-Context-Usage"] = str(trace["context_usage_ratio"])
    if trace.get("context_pressure"):
        headers["X-LocalAI-Context-Pressure"] = str(trace["context_pressure"])
    if trace.get("compaction_recommended"):
        headers["X-LocalAI-Compaction-Recommended"] = "true"
    if trace.get("session_turn"):
        headers["X-LocalAI-Session-Turn"] = str(trace["session_turn"])
    if trace.get("task_id"):
        headers["X-LocalAI-Task-ID"] = str(trace["task_id"])
    if trace.get("task_state"):
        headers["X-LocalAI-Task-State"] = str(trace["task_state"])
    if trace.get("task_revision") is not None:
        headers["X-LocalAI-Task-Revision"] = str(trace["task_revision"])
    if trace.get("task_completion_verified") is not None:
        headers["X-LocalAI-Task-Completion-Verified"] = (
            "true" if trace.get("task_completion_verified") else "false"
        )
    if trace.get("token_count_method"):
        headers["X-LocalAI-Token-Count-Method"] = str(trace["token_count_method"])
    if trace.get("tool_schema_pressure") and trace.get("tool_schema_pressure") != "normal":
        headers["X-LocalAI-Tool-Schema-Pressure"] = str(trace["tool_schema_pressure"])
        headers["X-LocalAI-Tool-Schema-Bytes"] = str(trace.get("tool_schema_bytes") or 0)
    return headers


def _flush_stats() -> None:
    try:
        GATEWAY_STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = GATEWAY_STATS_PATH.with_suffix(".json.tmp")
        with open(tmp, "w") as f:
            json.dump(stats, f)
        os.replace(tmp, GATEWAY_STATS_PATH)
    except OSError:
        pass


def _upstream_base() -> str:
    st = read_state()
    return f"http://{st.internal_host}:{st.internal_port}"


def _runtime_down_response() -> JSONResponse:
    st = read_state()
    if st.status == "starting":
        what, why = "The model is still loading.", "Runtime was started recently; a 27B model takes a moment to load."
        fix = "Wait for the runtime to finish loading, then retry."
    elif st.status in ("stopped", "stopping"):
        what, why = "The local AI runtime is not running.", "It was stopped from the Control Center or has not been started yet."
        fix = "Open http://127.0.0.1:8787 and click Start, or run: local-ai start"
    else:
        what, why = "The local AI runtime is unreachable.", st.error or "The inference process crashed or is not responding."
        fix = "Open http://127.0.0.1:8787 → Logs to see the cause, then Restart."
    return JSONResponse(
        status_code=503,
        content={"error": {
            "message": f"{what} {why} {fix}",
            "type": "runtime_unavailable",
            "what": what, "why": why, "how_to_fix": fix,
            "code": "runtime_unavailable",
        }},
    )


def _resolve_model_name(requested: str | None) -> str:
    st = read_state()
    served = st.target_path or st.target_model or requested or ""
    return served


def _public_model(requested: Any) -> str:
    if isinstance(requested, str) and requested.strip():
        return requested
    return str(load_config()["api"]["alias"])


def _begin_request() -> None:
    stats["requests_total"] += 1
    stats["requests_active"] += 1
    stats["last_request_at"] = time.time()
    _flush_stats()


def _end_request(*, error: bool = False) -> None:
    stats["requests_active"] = max(0, stats["requests_active"] - 1)
    if error:
        stats["errors_total"] += 1
    _flush_stats()


def _end_request_once(trace: dict[str, Any] | None, *, error: bool = False) -> None:
    if trace is not None:
        if trace.get("request_accounted"):
            return
        trace["request_accounted"] = True
    _end_request(error=error)


@app.get("/health")
async def health() -> dict[str, Any]:
    st = read_state()
    alive = pid_alive(st.pid)
    upstream_ok = False
    if alive:
        try:
            r = await _client.get(_upstream_base() + "/v1/models", timeout=2)
            upstream_ok = r.status_code < 500
        except httpx.HTTPError:
            try:
                r = await _client.get(_upstream_base() + "/metrics", timeout=2)
                upstream_ok = r.status_code < 500
            except httpx.HTTPError:
                upstream_ok = False
    return {
        "gateway": "ok",
        "runtime": {
            "status": st.status,
            "mode": st.mode,
            "process_alive": alive,
            "http_healthy": upstream_ok,
            "model_loaded": upstream_ok,
            "draft_loaded": upstream_ok and st.mode == "fast",
            "target_model": st.target_model,
            "draft_model": st.draft_model,
            "alias": st.alias,
        },
    }


@app.get("/gateway/stats")
async def gateway_stats() -> dict[str, Any]:
    """Live scheduler snapshot for App / Web / soak.

    ``scheduler.last_reject_code`` is the most recent admission rejection in
    this gateway process: ``local_queue_full``, ``local_queue_timeout``, or
    ``duplicate_inflight``. ``None`` means no reject since start. 429
    responses also send the same value as ``X-LocalAI-Queue-Reason``.
    """
    now = time.time()
    live_metrics = await _engine_last_request() if _inflight else {}
    inflight = []
    for source in _inflight.values():
        row = dict(source)
        if row.get("status") == "running" and live_metrics.get("metrics_source") == "current":
            row.update(live_metrics)
        row["elapsed_ms"] = round((now - float(row.get("submitted_at") or now)) * 1000, 2)
        if row.get("deadline_at"):
            row["deadline_remaining_s"] = round(max(0.0, float(row["deadline_at"]) - now), 2)
        inflight.append(row)
    engine_busy = live_metrics.get("metrics_source") == "current"
    sched = stats.get("scheduler")
    if isinstance(sched, dict):
        sched["hard_cancel"] = False
        sched["cooperative_cancel"] = True
        sched["metal_interrupt"] = "absent"
        sched["engine_generation_active"] = engine_busy
        production, artifact, deep, _promote = _token_caps()
        sched["agent_output_budget"] = artifact
        sched["production_max_tokens"] = production
        sched["deep_max_tokens"] = deep
    try:
        tasks = _task_supervisor.list(limit=200)
        task_states: dict[str, int] = {}
        for task in tasks:
            state = str(task.get("state") or "unknown")
            task_states[state] = task_states.get(state, 0) + 1
        task_health: dict[str, Any] = {
            "enabled": True,
            "tracked_tasks": len(tasks),
            "states": task_states,
            "completion_requires_verification": True,
        }
    except TaskSupervisorError as exc:
        task_health = {
            "enabled": False,
            "tracked_tasks": None,
            "states": {},
            "completion_requires_verification": True,
            "error": str(exc),
        }
    return {
        **stats,
        "inflight_requests": inflight,
        "task_supervisor": task_health,
    }


def _task_error(exc: TaskSupervisorError, *, status_code: int = 400) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {
        "type": "local_task_error",
        "code": "task_contract_error",
        "message": str(exc),
    }})


@app.post("/gateway/tasks")
async def create_gateway_task(request: Request) -> Response:
    body, err = await _read_json(request)
    if err:
        return err
    assert body is not None
    try:
        task = _task_supervisor.create(body)
    except TaskSupervisorError as exc:
        return _task_error(exc, status_code=409 if "already exists" in str(exc) else 400)
    return JSONResponse(status_code=201, content=task)


@app.get("/gateway/tasks")
async def list_gateway_tasks(limit: int = 50) -> dict[str, Any]:
    tasks = _task_supervisor.list(limit=limit)
    return {"object": "list", "data": tasks, "count": len(tasks)}


@app.get("/gateway/tasks/{task_id}")
async def get_gateway_task(task_id: str) -> Response:
    try:
        task = _task_supervisor.get(task_id)
    except TaskSupervisorError as exc:
        return _task_error(exc)
    if task is None:
        return JSONResponse(status_code=404, content={"error": {
            "type": "not_found_error", "code": "task_not_found",
            "message": "The task does not exist.",
        }})
    return JSONResponse(content=task)


@app.put("/gateway/tasks/{task_id}/contract")
async def set_gateway_task_contract(task_id: str, request: Request) -> Response:
    body, err = await _read_json(request)
    if err:
        return err
    assert body is not None
    try:
        task = _task_supervisor.set_contract(task_id, body)
    except TaskSupervisorError as exc:
        return _task_error(exc, status_code=404 if str(exc) == "task not found" else 409)
    return JSONResponse(content=task)


@app.post("/gateway/tasks/{task_id}/checkpoints")
async def checkpoint_gateway_task(task_id: str, request: Request) -> Response:
    body, err = await _read_json(request)
    if err:
        return err
    assert body is not None
    try:
        task = _task_supervisor.checkpoint(task_id, body)
    except TaskSupervisorError as exc:
        return _task_error(exc, status_code=404 if str(exc) == "task not found" else 409)
    return JSONResponse(content=task)


@app.post("/gateway/tasks/{task_id}/resume")
async def resume_gateway_task(task_id: str) -> Response:
    try:
        task = _task_supervisor.resume(task_id)
    except TaskSupervisorError as exc:
        return _task_error(exc, status_code=404 if str(exc) == "task not found" else 409)
    return JSONResponse(content=task)


@app.post("/gateway/tasks/{task_id}/cancel")
async def cancel_gateway_task(task_id: str) -> Response:
    try:
        task = _task_supervisor.cancel(task_id)
    except TaskSupervisorError as exc:
        return _task_error(exc, status_code=404 if str(exc) == "task not found" else 409)
    return JSONResponse(content=task)


@app.post("/gateway/tasks/{task_id}/verify")
async def verify_gateway_task(task_id: str, request: Request) -> Response:
    body, err = await _read_json(request)
    if err:
        return err
    assert body is not None
    try:
        task = _task_supervisor.verify(task_id, body.get("reports"))
    except TaskSupervisorError as exc:
        return _task_error(exc, status_code=404 if str(exc) == "task not found" else 400)
    return JSONResponse(content=task)


@app.post("/gateway/tasks/{task_id}/complete")
async def complete_gateway_task(task_id: str, request: Request) -> Response:
    body, err = await _read_json(request)
    if err:
        return err
    assert body is not None
    try:
        task = _task_supervisor.complete(task_id, body.get("reports"))
    except TaskSupervisorError as exc:
        status_code = 404 if str(exc) == "task not found" else 409
        return _task_error(exc, status_code=status_code)
    return JSONResponse(content=task)


@app.get("/metrics")
async def prometheus_metrics() -> Response:
    """Low-cardinality Prometheus exposition; never includes prompts or model paths."""
    sched = stats.get("scheduler") if isinstance(stats.get("scheduler"), dict) else {}
    lines = [
        "# HELP localai_gateway_requests_total Requests accepted by the gateway process.",
        "# TYPE localai_gateway_requests_total counter",
        f"localai_gateway_requests_total {int(stats.get('requests_total') or 0)}",
        "# TYPE localai_gateway_errors_total counter",
        f"localai_gateway_errors_total {int(stats.get('errors_total') or 0)}",
        "# TYPE localai_gateway_tokens_generated_total counter",
        f"localai_gateway_tokens_generated_total {int(stats.get('tokens_generated') or 0)}",
        "# TYPE localai_gateway_requests_active gauge",
        f"localai_gateway_requests_active {int(stats.get('requests_active') or 0)}",
        "# TYPE localai_gateway_queue_waiting gauge",
        f"localai_gateway_queue_waiting {int(sched.get('waiting') or 0)}",
        "# TYPE localai_gateway_queue_rejected_total counter",
        f"localai_gateway_queue_rejected_total {int(sched.get('rejected_total') or 0)}",
        "# TYPE localai_gateway_queue_timeouts_total counter",
        f"localai_gateway_queue_timeouts_total {int(sched.get('timeouts_total') or 0)}",
        "# TYPE localai_gateway_cancelled_total counter",
        f"localai_gateway_cancelled_total {int(sched.get('cancelled_total') or 0)}",
        "# TYPE localai_gateway_context_rejected_total counter",
        f"localai_gateway_context_rejected_total {int(sched.get('context_rejected_total') or 0)}",
        "# TYPE localai_gateway_budget_exhausted_total counter",
        f"localai_gateway_budget_exhausted_total {int(sched.get('budget_exhausted_total') or 0)}",
        "# TYPE localai_gateway_continuation_required_total counter",
        f"localai_gateway_continuation_required_total {int(sched.get('continuation_required_total') or 0)}",
        "# TYPE localai_gateway_adaptive_promotions_total counter",
        f"localai_gateway_adaptive_promotions_total {int(sched.get('adaptive_promotions_total') or 0)}",
        "# TYPE localai_gateway_context_warning_total counter",
        f"localai_gateway_context_warning_total {int(sched.get('context_warning_total') or 0)}",
        "# TYPE localai_gateway_context_critical_total counter",
        f"localai_gateway_context_critical_total {int(sched.get('context_critical_total') or 0)}",
        "# TYPE localai_gateway_client_compactions_observed_total counter",
        f"localai_gateway_client_compactions_observed_total {int(sched.get('client_compactions_observed_total') or 0)}",
        "# TYPE localai_gateway_prefix_changes_total counter",
        f"localai_gateway_prefix_changes_total {int(sched.get('prefix_changes_total') or 0)}",
        "# TYPE localai_gateway_cache_hits_total counter",
        f"localai_gateway_cache_hits_total {int(sched.get('cache_hits_total') or 0)}",
        "# TYPE localai_gateway_cache_misses_total counter",
        f"localai_gateway_cache_misses_total {int(sched.get('cache_misses_total') or 0)}",
        "# TYPE localai_gateway_tool_schema_warning_total counter",
        f"localai_gateway_tool_schema_warning_total {int(sched.get('tool_schema_warning_total') or 0)}",
        "# TYPE localai_gateway_idempotency_replays_total counter",
        f"localai_gateway_idempotency_replays_total {int(sched.get('idempotency_replays_total') or 0)}",
        "# TYPE localai_gateway_idempotency_conflicts_total counter",
        f"localai_gateway_idempotency_conflicts_total {int(sched.get('idempotency_conflicts_total') or 0)}",
        "# TYPE localai_gateway_idempotency_unavailable_total counter",
        f"localai_gateway_idempotency_unavailable_total {int(sched.get('idempotency_unavailable_total') or 0)}",
        "# TYPE localai_gateway_queue_wait_milliseconds gauge",
        f"localai_gateway_queue_wait_milliseconds {float(sched.get('last_queue_wait_ms') or 0):.3f}",
    ]
    return Response(
        content="\n".join(lines) + "\n",
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@app.post("/gateway/requests/{request_id}/cancel")
async def cancel_gateway_request(request_id: str) -> Response:
    trace = _inflight.get(request_id)
    if trace is None:
        return JSONResponse(status_code=404, content={"error": {
            "type": "not_found_error", "code": "request_not_active",
            "message": "The request is no longer queued or running.",
        }})
    if not trace.get("cancel_requested"):
        stats["scheduler"]["cancelled_total"] += 1
    trace["cancel_requested"] = True
    trace["cancel_reason"] = "user"
    trace["cancel_requested_at"] = time.time()
    task = _upstream_start_tasks.get(request_id)
    if task is not None and not task.done():
        task.cancel()
    upstream = _active_upstreams.get(request_id)
    if upstream is not None:
        # Closing the transport makes mlx_lm's handler run ctx.stop(). The
        # pinned DFlash patch observes it at the next prefill chunk boundary.
        await upstream.aclose()
        trace["upstream_transport_closed"] = True
    _flush_stats()
    return JSONResponse({
        "ok": True,
        "request_id": request_id,
        "status": trace.get("status"),
        "hard_cancel": False,
        "cooperative_cancel": True,
        "metal_interrupt": "absent",
        "message": (
            "Gateway and upstream transport cancelled. The pinned DFlash runtime "
            "checks ctx.stop() at each prefill chunk and decode boundary; this is "
            "cooperative cancellation, not a Metal kernel interrupt."
        ),
    })


@app.get("/v1/models")
async def models(request: Request) -> dict[str, Any]:
    _note_agent(request)
    st = read_state()
    cfg = load_config()
    alias = cfg["api"]["alias"]
    capabilities = context_capabilities(cfg)
    _production, max_output, _deep, _promote = _token_caps()
    data = [{
        "id": alias,
        "object": "model",
        "created": int(st.started_at or time.time()),
        "owned_by": "local",
        "context_window": capabilities["recommended_context_tokens"],
        "hard_context_window": capabilities["effective_context_tokens"],
        "compaction_trigger_tokens": capabilities["compaction_trigger_tokens"],
        "max_output_tokens": max_output,
    }]
    if st.target_model and st.target_model != alias:
        data.append({
            "id": st.target_model,
            "object": "model",
            "created": int(st.started_at or time.time()),
            "owned_by": "local",
            "context_window": capabilities["recommended_context_tokens"],
            "hard_context_window": capabilities["effective_context_tokens"],
            "compaction_trigger_tokens": capabilities["compaction_trigger_tokens"],
            "max_output_tokens": max_output,
        })
    created = int(st.started_at or time.time())
    seen = {row["id"] for row in data}
    for extra in ("sonnet", "haiku", "opus"):
        if extra not in seen:
            data.append({
                "id": extra,
                "object": "model",
                "created": created,
                "owned_by": "local",
                "context_window": capabilities["recommended_context_tokens"],
                "hard_context_window": capabilities["effective_context_tokens"],
                "compaction_trigger_tokens": capabilities["compaction_trigger_tokens"],
                "max_output_tokens": max_output,
            })
    return {"object": "list", "data": data}


async def _read_json(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return None, JSONResponse(status_code=400, content={"error": {
            "message": "Request body is not valid JSON.", "type": "invalid_request_error"}})
    if not isinstance(body, dict):
        return None, JSONResponse(status_code=400, content={"error": {
            "message": "Request body must be a JSON object.", "type": "invalid_request_error"}})
    return body, None


def _runtime_ready() -> JSONResponse | None:
    st = read_state()
    if not (st.status in ("running", "starting") and pid_alive(st.pid)):
        stats["errors_total"] += 1
        return _runtime_down_response()
    return None


async def _upstream_chat(chat: dict[str, Any]) -> httpx.Response:
    url = _upstream_base() + "/v1/chat/completions"
    headers = {"content-type": "application/json"}
    stream = bool(chat.get("stream"))
    # Callers must hold `_EngineLease` for the whole response, including SSE.
    last: httpx.Response | None = None
    for attempt in range(3):
        if stream:
            req = _client.build_request("POST", url, json=chat, headers=headers)
            last = await _client.send(req, stream=True)
        else:
            last = await _client.post(url, json=chat, headers=headers)
        if last.status_code != 404 or attempt == 2:
            if last.status_code >= 400:
                err_body = b""
                try:
                    err_body = await last.aread()
                except Exception:
                    err_body = b""
                dump = {
                    "status": last.status_code,
                    "attempt": attempt,
                    "stream": stream,
                    "error": err_body.decode("utf-8", "replace")[:2000],
                    "chat_keys": sorted(chat.keys()),
                    "bytes": len(json.dumps(chat, ensure_ascii=False)),
                    "max_tokens": chat.get("max_tokens"),
                    "tool_choice": chat.get("tool_choice"),
                    "tool_names": [
                        ((t.get("function") or {}).get("name") if isinstance(t, dict) else None)
                        for t in (chat.get("tools") or [])
                    ][:40],
                    "messages": [
                        {
                            "role": m.get("role"),
                            "content_len": len(m.get("content") or "") if isinstance(m.get("content"), str) else type(m.get("content")).__name__,
                            "keys": sorted(m.keys()) if isinstance(m, dict) else [],
                        }
                        for m in (chat.get("messages") or [])[:8]
                    ],
                }
                try:
                    (LOGS_DIR / "last_upstream_404.json").write_text(
                        json.dumps(dump, indent=2, ensure_ascii=False), encoding="utf-8"
                    )
                except Exception:
                    pass
                _log.warning("upstream chat %s %s", last.status_code, dump)
            return last
        try:
            await last.aread()
        except Exception:
            pass
        await last.aclose()
        await asyncio.sleep(1.5)
    assert last is not None
    return last


def _anthropic_error_from_upstream(r: httpx.Response) -> JSONResponse:
    """Never pass engine 404 through — Claude Code treats 404 as a missing model."""
    if r.status_code == 404:
        detail = ""
        try:
            payload = r.json()
            if isinstance(payload, dict):
                err = payload.get("error")
                if isinstance(err, str):
                    detail = err[:240]
                elif isinstance(err, dict):
                    detail = str(err.get("message") or "")[:240]
        except ValueError:
            detail = (r.text or "")[:240]
        extra = f" Engine: {detail}" if detail else ""
        return JSONResponse(status_code=503, content={
            "type": "error",
            "error": {
                "type": "api_error",
                "message": (
                    "The local runtime is busy, still loading, or rejected this "
                    "completion. Wait until Local AI shows Running, then send again. "
                    "This is not a missing-model error."
                    + extra
                ),
            },
        })
    try:
        payload = r.json()
    except ValueError:
        payload = {"type": "error", "error": {"type": "upstream_error", "message": r.text[:500]}}
    if isinstance(payload, dict) and "type" not in payload:
        payload = {"type": "error", "error": payload.get("error") or payload}
    return JSONResponse(status_code=r.status_code, content=payload)


async def _iter_heartbeat(
    upstream: httpx.Response,
    trace: dict[str, Any] | None = None,
) -> AsyncIterator[bytes]:
    """Yield upstream bytes; emit SSE comments while the engine is silent.

    Do not cancel the pending read on timeout — that would abort a long
    prefill and drop the real chunk when it finally arrives.
    """
    agen = upstream.aiter_bytes()
    pending: asyncio.Task[bytes] = asyncio.create_task(agen.__anext__())
    sse_tail = b""
    saw_payload = False
    last_keepalive = time.monotonic()
    try:
        while True:
            if trace is not None:
                if trace.get("cancel_requested"):
                    return
                deadline_at = trace.get("deadline_at")
                if deadline_at and time.time() >= float(deadline_at):
                    trace["cancel_requested"] = True
                    trace["cancel_reason"] = "deadline"
                    stats["scheduler"]["cancelled_total"] += 1
                    _flush_stats()
                    return
            try:
                chunk = await asyncio.wait_for(
                    asyncio.shield(pending),
                    timeout=min(STREAM_COMPLETION_PROBE_S, HEARTBEAT_S),
                )
            except asyncio.TimeoutError:
                # Some dflash streams finish generation but omit the terminal
                # SSE frame when the stop reason is `length`.  Do not leave the
                # single inference slot wedged forever: after at least one real
                # payload, verify that this exact engine request completed and
                # synthesize only the protocol terminator.
                before_id = trace.get("engine_request_id_before") if trace else None
                if saw_payload and trace is not None and "engine_request_id_before" in trace:
                    metrics = await _engine_last_request()
                    after_id = metrics.get("engine_request_id")
                    if (
                        after_id is not None
                        and after_id != before_id
                        and metrics.get("finish_reason")
                    ):
                        trace["synthetic_done"] = True
                        yield b"data: [DONE]\n\n"
                        return
                now = time.monotonic()
                if now - last_keepalive >= HEARTBEAT_S:
                    last_keepalive = now
                    yield KEEPALIVE
                continue
            except StopAsyncIteration:
                return
            yield chunk
            saw_payload = True
            marker_window = sse_tail + chunk
            if b"data: [DONE]" in marker_window:
                return
            if _TERMINAL_FINISH_RE.search(marker_window):
                if trace is not None:
                    trace["synthetic_done"] = "terminal_finish_reason"
                yield b"data: [DONE]\n\n"
                return
            sse_tail = marker_window[-256:]
            pending = asyncio.create_task(agen.__anext__())
    finally:
        if not pending.done():
            pending.cancel()
            try:
                await asyncio.wait_for(pending, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, StopAsyncIteration):
                pass


async def _stream_chat_passthrough(
    upstream: httpx.Response,
    *,
    lease: _EngineLease | None = None,
    trace: dict[str, Any] | None = None,
) -> StreamingResponse:
    async def gen() -> AsyncIterator[bytes]:
        completed = False
        finalized = False

        async def finalize(status: str) -> None:
            nonlocal finalized
            if finalized:
                return
            finalized = True
            await upstream.aclose()
            await _finish_trace(trace, status=status)
            if lease is not None:
                lease.release()
            _end_request_once(trace)

        try:
            async for chunk in _iter_heartbeat(upstream, trace):
                if chunk != KEEPALIVE:
                    if trace is not None and trace.get("gateway_ttft_ms") is None:
                        trace["gateway_ttft_ms"] = round(
                            (time.time() - trace["submitted_at"]) * 1000, 2
                        )
                    stats["tokens_generated"] += chunk.count(b'"delta"')
                # Release the scarce MLX slot *before* yielding the terminal
                # marker. Several agents stop reading as soon as they see
                # [DONE], so code after that yield may never run.
                if b"data: [DONE]" in chunk:
                    completed = True
                    await finalize("completed")
                    yield chunk
                    return
                yield chunk
            if trace is not None and trace.get("cancel_requested"):
                return
            completed = True
        finally:
            await finalize("completed" if completed else "cancelled")

    return StreamingResponse(
        gen(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "text/event-stream"),
        headers=_trace_headers(trace),
    )


async def _stream_mapped(
    upstream: httpx.Response,
    *,
    dialect: str,
    public_model: str,
    chat_request: dict[str, Any],
    lease: _EngineLease | None = None,
    trace: dict[str, Any] | None = None,
) -> StreamingResponse:
    mapper_r = ResponsesStreamMapper(model=public_model) if dialect == "responses" else None
    mapper_a = (
        AnthropicStreamMapper(
            model=public_model,
            input_tokens=int((trace or {}).get("estimated_input_tokens") or 0),
            budget_clipped=bool((trace or {}).get("budget_clipped")),
        )
        if dialect == "anthropic" else None
    )
    carry = b""

    async def gen() -> AsyncIterator[bytes]:
        nonlocal carry
        completed = False
        finalized = False

        async def finalize(status: str) -> None:
            nonlocal finalized
            if finalized:
                return
            finalized = True
            await upstream.aclose()
            await _finish_trace(trace, status=status)
            if lease is not None:
                lease.release()
            _end_request_once(trace)

        try:
            async for chunk in _iter_heartbeat(upstream, trace):
                if chunk == KEEPALIVE:
                    if dialect == "responses" and mapper_r is not None:
                        for ev in mapper_r.start_events():
                            yield ev
                    yield KEEPALIVE
                    continue
                if trace is not None and trace.get("gateway_ttft_ms") is None:
                    trace["gateway_ttft_ms"] = round(
                        (time.time() - trace["submitted_at"]) * 1000, 2
                    )
                stats["tokens_generated"] += chunk.count(b'"delta"')
                if dialect == "responses" and mapper_r is not None:
                    events, carry = map_chat_sse_chunk_to_responses(chunk, mapper_r, carry)
                    for ev in events:
                        if b"event: response.completed" in ev or b"event: response.incomplete" in ev:
                            completed = True
                            await finalize("completed")
                        yield ev
                elif dialect == "anthropic" and mapper_a is not None:
                    frames, carry = split_sse_frames(carry + chunk)
                    for frame in frames:
                        for payload in sse_data_payloads(frame):
                            if payload == "[DONE]":
                                metrics = await _engine_last_request()
                                mapper_a.set_engine_usage(
                                    input_tokens=metrics.get("prompt_tokens"),
                                    output_tokens=metrics.get("generated_tokens"),
                                )
                                if trace is not None:
                                    trace.update(metrics)
                            for ev in mapper_a.feed(payload):
                                if b"event: message_stop" in ev:
                                    completed = True
                                    await finalize("completed")
                                yield ev
            if trace is not None and trace.get("cancel_requested"):
                return
            if dialect == "responses" and mapper_r is not None:
                if carry.strip():
                    events, _ = map_chat_sse_chunk_to_responses(b"\n\n", mapper_r, carry)
                    for ev in events:
                        if b"event: response.completed" in ev or b"event: response.incomplete" in ev:
                            completed = True
                            await finalize("completed")
                        yield ev
                for ev in mapper_r.close():
                    if b"event: response.completed" in ev or b"event: response.incomplete" in ev:
                        completed = True
                        await finalize("completed")
                    yield ev
                remember_turn(
                    mapper_r.final_response(),
                    chat_request,
                    {"choices": [{"message": mapper_r.assistant_chat_message()}]},
                )
            elif dialect == "anthropic" and mapper_a is not None:
                if carry.strip():
                    frames, _ = split_sse_frames(carry + b"\n\n")
                    for frame in frames:
                        for payload in sse_data_payloads(frame):
                            if payload == "[DONE]":
                                metrics = await _engine_last_request()
                                mapper_a.set_engine_usage(
                                    input_tokens=metrics.get("prompt_tokens"),
                                    output_tokens=metrics.get("generated_tokens"),
                                )
                                if trace is not None:
                                    trace.update(metrics)
                            for ev in mapper_a.feed(payload):
                                if b"event: message_stop" in ev:
                                    completed = True
                                    await finalize("completed")
                                yield ev
                for ev in mapper_a.close():
                    if b"event: message_stop" in ev:
                        completed = True
                        await finalize("completed")
                    yield ev
            completed = True
        finally:
            await finalize("completed" if completed else "cancelled")

    return StreamingResponse(
        gen(), status_code=200, media_type="text/event-stream", headers=_trace_headers(trace)
    )


def _error_from_upstream(r: httpx.Response) -> JSONResponse:
    try:
        payload = r.json()
    except ValueError:
        payload = {"error": {"message": r.text[:500], "type": "upstream_error"}}
    return JSONResponse(status_code=r.status_code, content=payload)


async def _engine_completion_watchdog(
    lease: _EngineLease,
    upstream: httpx.Response,
    trace: dict[str, Any],
) -> None:
    """Release inference capacity when generation ends, even if a client vanishes.

    Agent CLIs may stop consuming an SSE body immediately after their own turn
    completes, or disconnect while a queued request is being admitted.  The
    runtime metrics are the authoritative generation lifecycle, so capacity is
    released as soon as this request's engine id completes.  Body cleanup gets
    a separate drain window to avoid truncating normal slow consumers.
    """
    before_id = trace.get("engine_request_id_before")
    deadline = time.monotonic() + 600.0
    while lease.held and time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        metrics = await _engine_last_request()
        after_id = metrics.get("engine_request_id")
        if after_id is None or after_id == before_id or not metrics.get("finish_reason"):
            continue
        trace["engine_completion_observed"] = True
        trace.update(metrics)
        lease.release()
        await asyncio.sleep(STREAM_DRAIN_TIMEOUT_S)
        if str(trace.get("request_id") or "") in _inflight:
            trace["stream_cleanup"] = "drain_timeout"
            await upstream.aclose()
            await _finish_trace(trace, status="completed")
            _end_request_once(trace)
        return


async def _begin_engine(
    chat: dict[str, Any], trace: dict[str, Any] | None = None,
) -> tuple[_EngineLease, httpx.Response]:
    lease = _EngineLease(trace)
    await lease.acquire()
    try:
        if trace is not None:
            previous = await _engine_last_request()
            trace["engine_request_id_before"] = previous.get("engine_request_id")
        request_id = str((trace or {}).get("request_id") or "")
        upstream_task = asyncio.create_task(_upstream_chat(chat))
        if request_id:
            _upstream_start_tasks[request_id] = upstream_task
        try:
            deadline_at = (trace or {}).get("deadline_at")
            timeout = max(0.01, float(deadline_at) - time.time()) if deadline_at else None
            upstream = await asyncio.wait_for(upstream_task, timeout=timeout)
        except asyncio.TimeoutError as exc:
            if trace is not None:
                trace["cancel_requested"] = True
                trace["cancel_reason"] = "deadline"
                stats["scheduler"]["cancelled_total"] += 1
            raise RequestCancelled("request deadline exceeded") from exc
        except asyncio.CancelledError as exc:
            if trace is not None and trace.get("cancel_requested"):
                raise RequestCancelled("request cancelled while starting upstream") from exc
            raise
        finally:
            if request_id:
                _upstream_start_tasks.pop(request_id, None)
        if request_id:
            _active_upstreams[request_id] = upstream
        if trace is not None and bool(chat.get("stream")):
            asyncio.create_task(_engine_completion_watchdog(lease, upstream, trace))
        return lease, upstream
    except BaseException:
        lease.release()
        raise


async def _handle_chat(request: Request) -> Response:
    down = _runtime_ready()
    if down:
        return down
    body, err = await _read_json(request)
    if err:
        return err
    assert body is not None
    requested = body.get("model")
    body["model"] = _resolve_model_name(requested if isinstance(requested, str) else None)
    chat = sanitize_chat_body(body)
    chat.pop("_forced_tool", None)
    trace = _new_trace(request, dialect="chat_completions", body=body, chat=chat)
    _apply_request_policy(request, chat, trace)
    if idempotent := _idempotent_preflight(trace):
        return idempotent
    if task_error := _attach_task_or_reject(trace):
        return task_error
    if context_error := await _admit_context_or_reject(chat, trace):
        return context_error
    _begin_request()
    if duplicate := await _duplicate_response(trace):
        _end_request(error=True)
        return duplicate
    try:
        lease, upstream = await _begin_engine(chat, trace)
    except RequestCancelled:
        await _finish_trace(trace, status="cancelled", error_type="cancelled")
        _end_request(error=True)
        return _cancelled_response(trace)
    except AdmissionRejected as e:
        await _finish_trace(trace, status="rejected", error_type=e.code)
        _end_request(error=True)
        return _queue_error(e, trace)
    except httpx.HTTPError as e:
        await _finish_trace(trace, status="error", error_type="upstream_transport")
        _end_request(error=True)
        return JSONResponse(status_code=502, content={"error": {
            "message": f"The runtime accepted the connection but the request failed: {e}. "
                       f"Check http://127.0.0.1:8787 → Logs.",
            "type": "upstream_error"}})
    if chat.get("stream"):
        return await _stream_chat_passthrough(upstream, lease=lease, trace=trace)
    try:
        if upstream.status_code == 404:
            st = read_state()
            await _finish_trace(trace, status="error", error_type="not_supported")
            _end_request(error=True)
            return JSONResponse(status_code=501, content={"error": {
                "message": "/v1/chat/completions is not supported by the current runtime engine "
                           f"({'dflash-mlx' if st.mode == 'fast' else 'mlx-lm'}).",
                "type": "not_supported"}})
        try:
            payload = upstream.json()
            usage = payload.get("usage") or {}
            stats["tokens_generated"] += int(usage.get("completion_tokens") or 0)
            finish = _choice_finish_reason(payload)
            if finish:
                trace["finish_reason"] = finish
        except ValueError:
            payload = None
        await _finish_trace(
            trace,
            status="completed" if upstream.status_code < 400 else "error",
            error_type=None if upstream.status_code < 400 else "upstream_error",
        )
        _end_request()
        if payload is not None:
            _remember_idempotent_json(trace, payload, status_code=upstream.status_code)
            return JSONResponse(
                status_code=upstream.status_code, content=payload, headers=_trace_headers(trace)
            )
        return Response(content=upstream.content, status_code=upstream.status_code,
                        media_type=upstream.headers.get("content-type"), headers=_trace_headers(trace))
    finally:
        if not chat.get("stream"):
            await upstream.aclose()
            lease.release()


async def _handle_responses(request: Request) -> Response:
    down = _runtime_ready()
    if down:
        return down
    body, err = await _read_json(request)
    if err:
        return err
    assert body is not None
    requested = body.get("model")
    public = _public_model(requested)
    try:
        chat = responses_to_chat(body)
    except ResponsesCompatError as e:
        return JSONResponse(status_code=400, content={"error": {"message": str(e), "type": "invalid_request_error"}})
    chat["model"] = _resolve_model_name(requested if isinstance(requested, str) else None)
    forced = chat.pop("_forced_tool", None)
    _ = forced
    trace = _new_trace(request, dialect="responses", body=body, chat=chat)
    _apply_request_policy(request, chat, trace)
    if idempotent := _idempotent_preflight(trace):
        return idempotent
    if task_error := _attach_task_or_reject(trace):
        return task_error
    if context_error := await _admit_context_or_reject(chat, trace):
        return context_error
    _begin_request()
    if duplicate := await _duplicate_response(trace):
        _end_request(error=True)
        return duplicate
    try:
        lease, upstream = await _begin_engine(chat, trace)
    except RequestCancelled:
        await _finish_trace(trace, status="cancelled", error_type="cancelled")
        _end_request(error=True)
        return _cancelled_response(trace)
    except AdmissionRejected as e:
        await _finish_trace(trace, status="rejected", error_type=e.code)
        _end_request(error=True)
        return _queue_error(e, trace)
    except httpx.HTTPError as e:
        await _finish_trace(trace, status="error", error_type="upstream_transport")
        _end_request(error=True)
        return JSONResponse(status_code=502, content={"error": {
            "message": f"The runtime accepted the connection but the request failed: {e}. "
                       f"Check http://127.0.0.1:8787 → Logs.",
            "type": "upstream_error"}})
    if chat.get("stream"):
        if upstream.status_code >= 400:
            data = await upstream.aread()
            await upstream.aclose()
            await _finish_trace(trace, status="error", error_type="upstream_error")
            lease.release()
            _end_request(error=True)
            try:
                return JSONResponse(status_code=upstream.status_code, content=json.loads(data))
            except json.JSONDecodeError:
                return JSONResponse(status_code=upstream.status_code, content={"error": {"message": data.decode(errors="replace")[:500]}})
        return await _stream_mapped(
            upstream, dialect="responses", public_model=public, chat_request=chat,
            lease=lease, trace=trace,
        )
    try:
        if upstream.status_code >= 400:
            await _finish_trace(trace, status="error", error_type="upstream_error")
            _end_request(error=True)
            return _error_from_upstream(upstream)
        payload = upstream.json()
        usage = payload.get("usage") or {}
        stats["tokens_generated"] += int(usage.get("completion_tokens") or 0)
        finish = _choice_finish_reason(payload)
        if finish:
            trace["finish_reason"] = finish
        resp = chat_to_responses(payload, public_model=public)
        remember_turn(resp, chat, payload)
        await _finish_trace(trace, status="completed")
        _end_request()
        _remember_idempotent_json(trace, resp)
        return JSONResponse(content=resp, headers=_trace_headers(trace))
    except ValueError:
        await _finish_trace(trace, status="error", error_type="invalid_upstream_json")
        _end_request(error=True)
        return JSONResponse(status_code=502, content={"error": {
            "message": "Runtime returned a non-JSON chat completion.",
            "type": "upstream_error"}})
    finally:
        if not chat.get("stream"):
            await upstream.aclose()
            lease.release()


async def _handle_messages(request: Request) -> Response:
    down = _runtime_ready()
    if down:
        return down
    body, err = await _read_json(request)
    if err:
        return err
    assert body is not None
    requested = body.get("model")
    public = _public_model(requested)
    try:
        chat = messages_to_chat(body)
    except AnthropicCompatError as e:
        return JSONResponse(status_code=400, content={"error": {"type": "invalid_request_error", "message": str(e)}})
    chat["model"] = _resolve_model_name(requested if isinstance(requested, str) else None)
    chat.pop("_forced_tool", None)
    trace = _new_trace(request, dialect="anthropic_messages", body=body, chat=chat)
    _apply_request_policy(request, chat, trace)
    if idempotent := _idempotent_preflight(trace):
        return idempotent
    if task_error := _attach_task_or_reject(trace):
        return task_error
    if context_error := await _admit_context_or_reject(chat, trace):
        return context_error
    _begin_request()
    if duplicate := await _duplicate_response(trace):
        _end_request(error=True)
        return duplicate
    try:
        lease, upstream = await _begin_engine(chat, trace)
    except RequestCancelled:
        await _finish_trace(trace, status="cancelled", error_type="cancelled")
        _end_request(error=True)
        return _cancelled_response(trace)
    except AdmissionRejected as e:
        await _finish_trace(trace, status="rejected", error_type=e.code)
        _end_request(error=True)
        return _queue_error(e, trace)
    except httpx.HTTPError as e:
        await _finish_trace(trace, status="error", error_type="upstream_transport")
        _end_request(error=True)
        return JSONResponse(status_code=502, content={"error": {
            "message": f"The runtime accepted the connection but the request failed: {e}. "
                       f"Check http://127.0.0.1:8787 → Logs.",
            "type": "upstream_error"}})
    if chat.get("stream"):
        if upstream.status_code >= 400:
            data = await upstream.aread()
            await upstream.aclose()
            await _finish_trace(trace, status="error", error_type="upstream_error")
            lease.release()
            _end_request(error=True)
            if upstream.status_code == 404:
                return _anthropic_error_from_upstream(upstream)
            try:
                return JSONResponse(status_code=upstream.status_code, content=json.loads(data))
            except json.JSONDecodeError:
                return JSONResponse(status_code=upstream.status_code, content={"error": {"message": data.decode(errors="replace")[:500]}})
        return await _stream_mapped(
            upstream, dialect="anthropic", public_model=public, chat_request=chat,
            lease=lease, trace=trace,
        )
    try:
        if upstream.status_code >= 400:
            await _finish_trace(trace, status="error", error_type="upstream_error")
            _end_request(error=True)
            return _anthropic_error_from_upstream(upstream)
        payload = upstream.json()
        usage = payload.get("usage") or {}
        stats["tokens_generated"] += int(usage.get("completion_tokens") or 0)
        finish = _choice_finish_reason(payload)
        if finish:
            trace["finish_reason"] = finish
        await _finish_trace(trace, status="completed")
        _end_request()
        translated = chat_to_messages(
            payload,
            public_model=public,
            budget_clipped=bool(trace.get("budget_clipped")),
        )
        _remember_idempotent_json(trace, translated)
        return JSONResponse(
            content=translated, headers=_trace_headers(trace)
        )
    except ValueError:
        await _finish_trace(trace, status="error", error_type="invalid_upstream_json")
        _end_request(error=True)
        return JSONResponse(status_code=502, content={"error": {
            "message": "Runtime returned a non-JSON chat completion.",
            "type": "upstream_error"}})
    finally:
        if not chat.get("stream"):
            await upstream.aclose()
            lease.release()


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    return await _handle_chat(request)


@app.post("/v1/completions")
async def completions(request: Request) -> Response:
    """Legacy completions: pass through. Agents should use chat / responses / messages."""
    down = _runtime_ready()
    if down:
        return down
    body, err = await _read_json(request)
    if err:
        return err
    assert body is not None
    if "model" in body:
        body["model"] = _resolve_model_name(body.get("model") if isinstance(body.get("model"), str) else None)
    trace = _new_trace(request, dialect="legacy_completions", body=body, chat=body)
    if idempotent := _idempotent_preflight(trace):
        return idempotent
    if task_error := _attach_task_or_reject(trace):
        return task_error
    if context_error := await _admit_context_or_reject(body, trace):
        return context_error
    _begin_request()
    url = _upstream_base() + "/v1/completions"
    lease = _EngineLease(trace)
    try:
        await lease.acquire()
        if body.get("stream"):
            req = _client.build_request("POST", url, json=body, headers={"content-type": "application/json"})
            upstream = await _client.send(req, stream=True)
            return await _stream_chat_passthrough(upstream, lease=lease, trace=trace)
        r = await _client.post(url, json=body, headers={"content-type": "application/json"})
        await _finish_trace(
            trace, status="completed" if r.status_code < 400 else "error",
            error_type=None if r.status_code < 400 else "upstream_error",
        )
        _end_request()
        try:
            payload = r.json()
            _remember_idempotent_json(trace, payload, status_code=r.status_code)
            return JSONResponse(status_code=r.status_code, content=payload, headers=_trace_headers(trace))
        except ValueError:
            return Response(content=r.content, status_code=r.status_code, headers=_trace_headers(trace))
        finally:
            lease.release()
    except AdmissionRejected as e:
        await _finish_trace(trace, status="rejected", error_type=e.code)
        _end_request(error=True)
        return _queue_error(e, trace)
    except httpx.HTTPError as e:
        lease.release()
        await _finish_trace(trace, status="error", error_type="upstream_transport")
        _end_request(error=True)
        return JSONResponse(status_code=502, content={"error": {
            "message": f"The runtime accepted the connection but the request failed: {e}.",
            "type": "upstream_error"}})


@app.post("/v1/responses")
async def responses(request: Request) -> Response:
    return await _handle_responses(request)


@app.post("/v1/messages")
async def anthropic_messages(request: Request) -> Response:
    return await _handle_messages(request)


def _estimate_input_tokens(body: dict[str, Any]) -> int:
    """Compatibility fallback for malformed/non-chat count-token probes."""
    blob = json.dumps(body, ensure_ascii=False, separators=(",", ":"), default=str)
    return max(1, (len(blob.encode("utf-8")) + 2) // 3)


@app.post("/v1/messages/count_tokens")
async def anthropic_count_tokens(request: Request) -> Response:
    """Claude Code probes this before a turn. Return a cheap estimate, never 404."""
    _note_agent(request)
    body, err = await _read_json(request)
    if err:
        return err
    assert body is not None
    method = "conservative_estimate"
    try:
        chat = messages_to_chat(body)
        n, method = count_chat_tokens(chat)
    except (AnthropicCompatError, TypeError, ValueError):
        n = _estimate_input_tokens(body)
    return JSONResponse({
        "input_tokens": n,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    }, headers={"X-LocalAI-Token-Count-Method": method})


@app.api_route("/api/hello", methods=["GET", "HEAD"])
async def anthropic_hello() -> Response:
    """Claude Code pings this to see if the origin looks like Anthropic."""
    return JSONResponse({"ok": True})


def main() -> None:
    import uvicorn
    cfg = load_config()
    uvicorn.run("backend.gateway:app",
                host=cfg["api"]["host"], port=cfg["api"]["port"],
                log_level="warning")


if __name__ == "__main__":
    main()
