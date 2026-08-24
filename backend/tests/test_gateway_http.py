"""HTTP-level gateway adapter tests.

These hit FastAPI routes with a fake Chat Completions upstream so they prove
the wiring (sanitize, Responses, Anthropic, SSE) without loading 27B.
"""

from __future__ import annotations

import json
import asyncio
import time
from collections.abc import Iterator
from typing import Any, AsyncIterator

import pytest
from fastapi.testclient import TestClient

import backend.gateway as gw
import backend.task_supervisor as task_mod
from backend.task_supervisor import TaskSupervisor


class FakeUpstream:
    def __init__(
        self,
        *,
        status: int = 200,
        payload: dict[str, Any] | None = None,
        chunks: list[bytes] | None = None,
        delay_first_s: float = 0,
    ) -> None:
        self.status_code = status
        self._payload = payload
        self._chunks = chunks or []
        self._delay_first_s = delay_first_s
        self.headers = {
            "content-type": "text/event-stream" if chunks is not None else "application/json",
        }
        self.content = json.dumps(payload or {}).encode()

    def json(self) -> dict[str, Any]:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    async def aread(self) -> bytes:
        return self.content

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        if self._delay_first_s:
            import asyncio
            await asyncio.sleep(self._delay_first_s)
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        return None


class HangingAfterDoneUpstream(FakeUpstream):
    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        import asyncio

        yield SSE_TEXT
        await asyncio.Event().wait()


class HangingWithoutDoneUpstream(FakeUpstream):
    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        import asyncio

        yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
        await asyncio.Event().wait()


TEXT_PAYLOAD = {
    "id": "chatcmpl_test",
    "object": "chat.completion",
    "model": "local",
    "choices": [{
        "index": 0,
        "finish_reason": "stop",
        "message": {"role": "assistant", "content": "ok"},
    }],
    "usage": {"prompt_tokens": 8, "completion_tokens": 1},
}

TOOL_PAYLOAD = {
    "id": "chatcmpl_tool",
    "object": "chat.completion",
    "model": "local",
    "choices": [{
        "index": 0,
        "finish_reason": "tool_calls",
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {"name": "read_file", "arguments": "{\"path\":\"a.py\"}"},
            }],
        },
    }],
    "usage": {"prompt_tokens": 20, "completion_tokens": 12},
}

SSE_TEXT = (
    b'data: {"choices":[{"delta":{"content":"hel"}}]}\n\n'
    b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)

SSE_TOOL = (
    b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":{"name":"bash","arguments":""}}]}}]}\n\n'
    b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\"command\\":\\"ls\\"}"}}]}}]}\n\n'
    b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n'
    b"data: [DONE]\n\n"
)


@pytest.fixture
def captured() -> dict[str, Any]:
    return {"chat": None}


@pytest.fixture(autouse=True)
def _reset_engine_lock() -> Iterator[None]:
    gw._chat_lock = asyncio.Lock()
    gw._idempotent_results.clear()
    gw.stats["idempotency_records"] = {}
    gw.stats["recent_requests"] = [
        row for row in (gw.stats.get("recent_requests") or [])
        if not row.get("idempotency_key_fingerprint")
    ]
    yield
    gw._chat_lock = asyncio.Lock()
    gw._inflight.clear()
    gw._idempotent_results.clear()
    gw.stats["idempotency_records"] = {}
    gw.stats["scheduler"]["active"] = 0
    gw.stats["scheduler"]["waiting"] = 0


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, captured: dict[str, Any]) -> TestClient:
    monkeypatch.setattr(gw, "_runtime_ready", lambda: None)

    async def fake_upstream(chat: dict[str, Any]) -> FakeUpstream:
        captured["chat"] = json.loads(json.dumps(chat))
        if chat.get("stream"):
            chunks = [SSE_TOOL] if chat.get("tools") else [SSE_TEXT]
            return FakeUpstream(chunks=chunks)
        if chat.get("tools"):
            return FakeUpstream(payload=TOOL_PAYLOAD)
        return FakeUpstream(payload=TEXT_PAYLOAD)

    monkeypatch.setattr(gw, "_upstream_chat", fake_upstream)
    monkeypatch.setattr(gw, "_resolve_model_name", lambda requested: "served-model")

    async def fake_metrics() -> dict[str, Any]:
        return {
            "prompt_tokens": 8,
            "prefill_tokens_physical": 8,
            "prefill_tokens_restored": 0,
            "cache_status": "COLD",
            "prefill_ms": 12.0,
            "engine_ttft_ms": 15.0,
            "decode_tok_s": 70.0,
            "acceptance_rate": 0.8,
        }

    monkeypatch.setattr(gw, "_engine_last_request", fake_metrics)
    return TestClient(gw.app)


def test_chat_function_tool_choice_is_sanitized(client: TestClient, captured: dict[str, Any]) -> None:
    r = client.post("/v1/chat/completions", json={
        "model": "Qwen3.8-27B-Heretic-8bit",
        "messages": [{"role": "user", "content": "open a.py"}],
        "tool_choice": {"type": "function", "function": {"name": "read_file"}},
        "tools": [{
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }],
        "stream": False,
    }, headers={"User-Agent": "Grok/1.0"})
    assert r.status_code == 200, r.text
    chat = captured["chat"]
    assert chat is not None
    assert chat["tool_choice"] == "auto"
    assert chat["temperature"] == 0
    assert chat["messages"][-1]["content"] == "Use the `read_file` tool for this request."
    assert "_forced_tool" not in chat
    data = r.json()
    assert data["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "read_file"
    assert gw.stats["agents_seen"].get("grok")


def test_responses_grok_body_becomes_chat_and_returns_response(
    client: TestClient, captured: dict[str, Any],
) -> None:
    r = client.post("/v1/responses", json={
        "model": "Qwen3.8-27B-Heretic-8bit",
        "stream": False,
        "tool_choice": {"type": "function", "name": "read_file"},
        "reasoning": {"effort": "high"},
        "store": True,
        "previous_response_id": "resp_missing",
        "instructions": "You are a coding agent.",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "open a.py"}]}],
        "tools": [{
            "type": "function",
            "name": "read_file",
            "description": "Read a file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        }],
        "max_output_tokens": 256,
    })
    assert r.status_code == 200, r.text
    chat = captured["chat"]
    assert chat["stream"] is False
    assert chat["tool_choice"] == "auto"
    assert chat["max_tokens"] == 256
    assert "reasoning" not in chat
    assert chat["chat_template_kwargs"]["enable_thinking"] is False
    assert r.headers["x-localai-profile"] == "production"
    assert r.headers["x-localai-max-tokens"] == "256"
    assert "store" not in chat
    body = r.json()
    assert body["object"] == "response"
    kinds = [o["type"] for o in body["output"]]
    assert "function_call" in kinds


def test_tiny_response_disables_thinking_to_protect_visible_output(
    client: TestClient, captured: dict[str, Any],
) -> None:
    r = client.post("/v1/responses", json={
        "model": "local",
        "input": "Reply with exactly: pong",
        "reasoning": {"effort": "high"},
        "max_output_tokens": 32,
    })
    assert r.status_code == 200, r.text
    assert captured["chat"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert r.headers["x-localai-request-id"].startswith("req_")
    assert float(r.headers["x-localai-queue-wait-ms"]) >= 0
    trace = gw.stats["recent_requests"][-1]
    assert trace["dialect"] == "responses"
    assert trace["prefill_ms"] == 12.0
    assert trace["prompt_fingerprint"]
    assert "request_content" not in trace
    assert captured["chat"]["temperature"] == 0


def test_responses_stream_emits_text_delta_and_completed(client: TestClient) -> None:
    with client.stream("POST", "/v1/responses", json={
        "model": "local",
        "stream": True,
        "input": "hi",
    }) as r:
        assert r.status_code == 200, r.read()
        text = b"".join(r.iter_bytes()).decode()
    assert "response.output_text.delta" in text
    assert "hel" in text
    assert "response.completed" in text


def test_responses_length_is_incomplete_end_to_end(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_upstream(_chat: dict[str, Any]) -> FakeUpstream:
        return FakeUpstream(payload={
            "id": "chatcmpl_partial",
            "object": "chat.completion",
            "model": "local",
            "choices": [{
                "index": 0,
                "finish_reason": "length",
                "message": {"role": "assistant", "content": "partial"},
            }],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4096},
        })

    monkeypatch.setattr(gw, "_upstream_chat", fake_upstream)
    response = client.post("/v1/responses", json={
        "model": "local", "input": "long job", "max_output_tokens": 32000,
    }, headers={"User-Agent": "codex-cli"})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "incomplete"
    assert response.json()["incomplete_details"]["reason"] == "max_output_tokens"
    assert response.headers["x-localai-finish-class"] == "budget_exhausted"
    assert response.headers["x-localai-continuation-required"] == "true"


def test_responses_stream_maps_tool_call_arguments(client: TestClient) -> None:
    with client.stream("POST", "/v1/responses", json={
        "model": "local",
        "stream": True,
        "input": "list files",
        "tools": [{"type": "function", "name": "bash", "parameters": {}}],
    }) as r:
        assert r.status_code == 200, r.read()
        text = b"".join(r.iter_bytes()).decode()
    assert "response.function_call_arguments.delta" in text
    assert "ls" in text
    assert "response.completed" in text


def test_anthropic_messages_tool_use(client: TestClient, captured: dict[str, Any]) -> None:
    r = client.post(
        "/v1/messages",
        json={
            "model": "Qwen3.8-27B-Heretic-8bit",
            "max_tokens": 128,
            "system": "Be brief.",
            "tool_choice": {"type": "tool", "name": "read_file"},
            "tools": [{
                "name": "read_file",
                "description": "Read a file",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
            }],
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "open a.py"}]},
            ],
        },
        headers={"anthropic-version": "2023-06-01", "User-Agent": "claude-cli/1.0"},
    )
    assert r.status_code == 200, r.text
    chat = captured["chat"]
    assert chat["tool_choice"] == "auto"
    assert chat["messages"][0]["role"] == "system"
    body = r.json()
    assert body["type"] == "message"
    assert body["stop_reason"] == "tool_use"
    assert body["content"][0]["type"] == "tool_use"
    assert body["content"][0]["name"] == "read_file"
    assert gw.stats["agents_seen"].get("claude-code")


def test_anthropic_messages_stream(client: TestClient) -> None:
    with client.stream(
        "POST",
        "/v1/messages",
        json={
            "model": "local",
            "max_tokens": 32,
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers={"anthropic-version": "2023-06-01"},
    ) as r:
        assert r.status_code == 200, r.read()
        text = b"".join(r.iter_bytes()).decode()
    assert "message_start" in text
    assert "content_block_delta" in text
    assert "message_stop" in text


def test_normalize_asgi_scope_splits_embedded_query() -> None:
    scope = {
        "path": "/v1/messages?beta=true",
        "raw_path": b"/v1/messages?beta=true",
        "query_string": b"",
    }
    gw.normalize_asgi_scope(scope)
    assert scope["path"] == "/v1/messages"
    assert scope["query_string"] == b"beta=true"
    assert scope["raw_path"] == b"/v1/messages"


def test_normalize_asgi_scope_decodes_percent_question() -> None:
    scope = {
        "path": "/v1/messages%3Fbeta%3Dtrue",
        "raw_path": b"/v1/messages%3Fbeta%3Dtrue",
        "query_string": b"",
    }
    gw.normalize_asgi_scope(scope)
    assert scope["path"] == "/v1/messages"
    assert b"beta=true" in scope["query_string"]


def test_normalize_asgi_scope_collapses_double_slash() -> None:
    scope = {"path": "//v1/messages", "raw_path": b"//v1/messages", "query_string": b""}
    gw.normalize_asgi_scope(scope)
    assert scope["path"] == "/v1/messages"


def test_anthropic_messages_beta_query(client: TestClient) -> None:
    r = client.post(
        "/v1/messages?beta=true",
        json={
            "model": "local",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers={"anthropic-version": "2023-06-01"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["type"] == "message"


def test_anthropic_count_tokens(client: TestClient) -> None:
    r = client.post(
        "/v1/messages/count_tokens",
        json={
            "model": "local",
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers={"anthropic-version": "2023-06-01"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["input_tokens"] >= 1
    assert r.headers["x-localai-token-count-method"] in {
        "exact_chat_template", "conservative_estimate",
    }


def test_context_rejected_before_upstream(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, captured: dict[str, Any],
) -> None:
    from backend.core.context_window import ContextWindowExceeded

    details = {
        "input_tokens": 950, "output_tokens": 100, "reserve_tokens": 50,
        "required_tokens": 1100, "available_input_tokens": 850,
        "effective_context_tokens": 1000, "engine_context_tokens": 1000,
        "model_context_tokens": 2000, "tokenizer_context_tokens": 2000,
        "tokenizer_available": True, "target_model": "local", "target_path": "/model",
        "count_method": "exact_chat_template", "accepted": False,
        "history_truncated": False, "policy": "min(engine, model, tokenizer)",
    }
    monkeypatch.setattr(
        gw, "admit_request_context",
        lambda chat: (_ for _ in ()).throw(ContextWindowExceeded(details)),
    )
    captured["chat"] = None
    response = client.post("/v1/chat/completions", json={
        "model": "local", "messages": [{"role": "user", "content": "large"}],
        "max_tokens": 100,
    })
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "context_length_exceeded"
    assert response.json()["error"]["details"]["history_truncated"] is False
    assert captured["chat"] is None


def test_prometheus_metrics_are_low_cardinality(client: TestClient) -> None:
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "localai_gateway_requests_total" in response.text
    assert "localai_gateway_context_rejected_total" in response.text
    assert "prompt_fingerprint" not in response.text


def test_anthropic_hello(client: TestClient) -> None:
    assert client.get("/api/hello").status_code == 200
    assert client.head("/api/hello").status_code == 200


def test_anthropic_engine_404_becomes_503(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gw, "_runtime_ready", lambda: None)
    monkeypatch.setattr(gw, "_resolve_model_name", lambda requested: "served-model")

    async def fake_404(chat: dict[str, Any]) -> FakeUpstream:
        return FakeUpstream(status=404, payload={"error": {"message": "not found"}})

    monkeypatch.setattr(gw, "_upstream_chat", fake_404)
    c = TestClient(gw.app)
    r = c.post(
        "/v1/messages?beta=true",
        json={
            "model": "Qwen3.8-27B-Heretic-8bit",
            "max_tokens": 8,
            "messages": [{"role": "user", "content": "hi"}],
        },
        headers={"anthropic-version": "2023-06-01"},
    )
    assert r.status_code == 503, r.text
    body = r.json()
    assert body["type"] == "error"
    assert "missing-model" in body["error"]["message"]


def test_sse_heartbeat_during_prefill(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gw, "_runtime_ready", lambda: None)
    monkeypatch.setattr(gw, "HEARTBEAT_S", 0.12)
    monkeypatch.setattr(gw, "_resolve_model_name", lambda requested: "served-model")

    async def slow_upstream(chat: dict[str, Any]) -> FakeUpstream:
        return FakeUpstream(chunks=[SSE_TEXT], delay_first_s=0.35)

    monkeypatch.setattr(gw, "_upstream_chat", slow_upstream)
    c = TestClient(gw.app)
    with c.stream("POST", "/v1/chat/completions", json={
        "model": "local",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }) as r:
        assert r.status_code == 200, r.read()
        text = b"".join(r.iter_bytes()).decode()
    assert ": keepalive" in text
    assert "hel" in text


def test_sse_done_releases_even_if_upstream_keeps_socket_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gw, "_runtime_ready", lambda: None)
    monkeypatch.setattr(gw, "_resolve_model_name", lambda requested: "served-model")

    async def hanging_upstream(chat: dict[str, Any]) -> FakeUpstream:
        return HangingAfterDoneUpstream(chunks=[SSE_TEXT])

    async def fake_metrics() -> dict[str, Any]:
        return {}

    monkeypatch.setattr(gw, "_upstream_chat", hanging_upstream)
    monkeypatch.setattr(gw, "_engine_last_request", fake_metrics)
    c = TestClient(gw.app)
    with c.stream("POST", "/v1/chat/completions", json={
        "model": "local",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }) as r:
        assert r.status_code == 200
        text = b"".join(r.iter_bytes()).decode()
    assert "[DONE]" in text
    assert gw.stats["scheduler"]["active"] == 0
    assert not gw._chat_lock.locked()


def test_sse_synthesizes_done_when_matching_engine_request_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gw, "_runtime_ready", lambda: None)
    monkeypatch.setattr(gw, "_resolve_model_name", lambda requested: "served-model")
    monkeypatch.setattr(gw, "STREAM_COMPLETION_PROBE_S", 0.01)

    async def hanging_upstream(chat: dict[str, Any]) -> FakeUpstream:
        return HangingWithoutDoneUpstream(chunks=[])

    calls = 0

    async def fake_metrics() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"engine_request_id": 40, "finish_reason": "stop"}
        return {"engine_request_id": 41, "finish_reason": "length"}

    monkeypatch.setattr(gw, "_upstream_chat", hanging_upstream)
    monkeypatch.setattr(gw, "_engine_last_request", fake_metrics)
    c = TestClient(gw.app)
    with c.stream("POST", "/v1/chat/completions", json={
        "model": "local",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }) as r:
        assert r.status_code == 200
        text = b"".join(r.iter_bytes()).decode()
    assert "ok" in text
    assert "[DONE]" in text
    assert gw.stats["recent_requests"][-1]["synthetic_done"] is True
    assert gw.stats["scheduler"]["active"] == 0


def test_grok_auxiliary_request_yields_engine_to_main_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gw, "AUXILIARY_GRACE_S", 0.05)

    async def scenario() -> None:
        aux = gw._EngineLease({
            "agent": "grok",
            "max_tokens": 100,
            "tool_count": 1,
            "request_bytes": 1_000,
        })
        main = gw._EngineLease({
            "agent": "grok",
            "max_tokens": 4_096,
            "tool_count": 24,
            "request_bytes": 80_000,
        })
        aux_task = asyncio.create_task(aux.acquire())
        await asyncio.sleep(0.01)
        await main.acquire()
        assert main.held is True
        assert aux.held is False
        main.release()
        await aux_task
        assert aux.held is True
        aux.release()

    asyncio.run(scenario())


def test_parallel_anthropic_streams_use_one_engine_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """CodeG probes in parallel. The engine slot must cover SSE, not just POST."""
    monkeypatch.setattr(gw, "_runtime_ready", lambda: None)
    monkeypatch.setattr(gw, "_resolve_model_name", lambda requested: "served-model")
    stream_n = 0
    stream_peak = 0

    class CountingUpstream(FakeUpstream):
        async def aiter_bytes(self) -> AsyncIterator[bytes]:
            nonlocal stream_n, stream_peak
            stream_n += 1
            stream_peak = max(stream_peak, stream_n)
            try:
                async for chunk in super().aiter_bytes():
                    yield chunk
            finally:
                stream_n -= 1

    async def tracked(chat: dict[str, Any]) -> CountingUpstream:
        return CountingUpstream(chunks=[SSE_TEXT], delay_first_s=0.12)

    monkeypatch.setattr(gw, "_upstream_chat", tracked)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=gw.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as ac:
            headers = {"anthropic-version": "2023-06-01"}

            async def one(i: int) -> None:
                payload = {
                    "model": "local",
                    "max_tokens": 32,
                    "stream": True,
                    "messages": [{"role": "user", "content": f"hi {i}"}],
                }
                async with ac.stream("POST", "/v1/messages", json=payload, headers=headers) as r:
                    assert r.status_code == 200
                    await r.aread()

            await asyncio.gather(one(1), one(2))

    import asyncio
    import httpx
    asyncio.run(_run())
    assert stream_peak == 1, stream_peak
    assert not gw._chat_lock.locked()


def test_duplicate_anthropic_request_is_not_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gw, "_runtime_ready", lambda: None)
    monkeypatch.setattr(gw, "_resolve_model_name", lambda requested: "served-model")

    async def tracked(chat: dict[str, Any]) -> FakeUpstream:
        return FakeUpstream(chunks=[SSE_TEXT], delay_first_s=0.15)

    monkeypatch.setattr(gw, "_upstream_chat", tracked)

    async def _run() -> list[int]:
        import httpx
        transport = httpx.ASGITransport(app=gw.app)
        payload = {
            "model": "local", "max_tokens": 32, "stream": True,
            "messages": [{"role": "user", "content": "same request"}],
        }
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as ac:
            async def one() -> int:
                async with ac.stream("POST", "/v1/messages", json=payload) as response:
                    await response.aread()
                    return response.status_code
            return await asyncio.gather(one(), one())

    statuses = asyncio.run(_run())
    assert sorted(statuses) == [200, 409]
    assert gw.stats["scheduler"]["last_reject_code"] == "duplicate_inflight"


def test_nonstream_request_can_be_cancelled_by_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gw, "_runtime_ready", lambda: None)
    monkeypatch.setattr(gw, "_resolve_model_name", lambda requested: "served-model")
    entered = asyncio.Event()

    async def hanging(chat: dict[str, Any]) -> FakeUpstream:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(gw, "_upstream_chat", hanging)

    async def _run() -> None:
        import httpx
        transport = httpx.ASGITransport(app=gw.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as ac:
            pending = asyncio.create_task(ac.post("/v1/messages", json={
                "model": "local", "max_tokens": 64,
                "messages": [{"role": "user", "content": "long task"}],
            }))
            await asyncio.wait_for(entered.wait(), timeout=1)
            active = next(row for row in gw._inflight.values() if row.get("status") == "running")
            cancelled = await ac.post(f"/gateway/requests/{active['request_id']}/cancel")
            assert cancelled.status_code == 200
            body = cancelled.json()
            assert body["ok"] is True
            assert body["hard_cancel"] is False
            assert body["cooperative_cancel"] is True
            assert body["metal_interrupt"] == "absent"
            result = await asyncio.wait_for(pending, timeout=1)
            assert result.status_code == 409
            assert result.json()["error"]["code"] == "request_cancelled"

    asyncio.run(_run())
    assert not gw._chat_lock.locked()


def test_queue_full_and_timeout_use_distinct_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gw, "_runtime_ready", lambda: None)
    monkeypatch.setattr(gw, "_resolve_model_name", lambda requested: "served-model")
    monkeypatch.setattr(gw, "MAX_QUEUE", 1)
    monkeypatch.setattr(gw, "QUEUE_TIMEOUT_S", 0.35)
    monkeypatch.setattr(gw, "_queue_wait_budget_s", lambda: 0.35)
    entered = asyncio.Event()
    release_hold = asyncio.Event()

    async def hanging(chat: dict[str, Any]) -> FakeUpstream:
        entered.set()
        await release_hold.wait()
        return FakeUpstream(payload=TEXT_PAYLOAD)

    monkeypatch.setattr(gw, "_upstream_chat", hanging)

    async def _run() -> None:
        import httpx
        gw._chat_lock = asyncio.Lock()
        transport = httpx.ASGITransport(app=gw.app)
        payload = {
            "model": "local", "max_tokens": 16,
            "messages": [{"role": "user", "content": "hold"}],
        }
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as ac:
            first = asyncio.create_task(ac.post("/v1/messages", json=payload))
            await asyncio.wait_for(entered.wait(), timeout=1)
            waiter = asyncio.create_task(ac.post("/v1/messages", json={
                **payload, "messages": [{"role": "user", "content": "wait"}],
            }))
            await asyncio.sleep(0.05)
            full = await ac.post("/v1/messages", json={
                **payload, "messages": [{"role": "user", "content": "overflow"}],
            })
            assert full.status_code == 429, full.text
            assert full.json()["type"] == "error"
            assert full.json()["error"]["code"] == "local_queue_full"
            assert full.json()["error"]["reason"] == "concurrency_limit"
            assert "not a missing model" in full.json()["error"]["message"]
            assert full.headers.get("x-localai-queue-reason") == "local_queue_full"
            assert gw.stats["scheduler"]["last_reject_code"] == "local_queue_full"

            timed = await asyncio.wait_for(waiter, timeout=2)
            assert timed.status_code == 429, timed.text
            assert timed.json()["error"]["code"] == "local_queue_timeout"
            assert timed.json()["error"]["reason"] == "wait_timeout"
            assert gw.stats["scheduler"]["last_reject_code"] == "local_queue_timeout"

            release_hold.set()
            held = await first
            assert held.status_code == 200, held.text

    asyncio.run(_run())
    assert not gw._chat_lock.locked()
    assert gw.stats["scheduler"]["active"] == 0
    assert gw.stats["scheduler"]["waiting"] == 0


def test_queue_wait_budget_inherits_occupant_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gw, "QUEUE_TIMEOUT_S", 5.0)
    gw._inflight.clear()
    assert gw._queue_wait_budget_s() == 5.0
    gw._inflight["occ"] = {"status": "running", "deadline_at": time.time() + 40}
    assert gw._queue_wait_budget_s() >= 40
    gw._inflight.clear()


def test_twenty_serial_turns_never_429(client: TestClient) -> None:
    for i in range(20):
        r = client.post("/v1/messages", json={
            "model": "local",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": f"turn {i}"}],
        })
        assert r.status_code == 200, r.text
        assert r.json()["type"] == "message"
    assert gw.stats["scheduler"]["active"] == 0
    assert gw.stats["scheduler"]["waiting"] == 0
    assert not gw._chat_lock.locked()


def test_queued_cancel_does_not_run_after_occupant_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A waiter cancelled in queue must not start the engine when the slot frees."""
    monkeypatch.setattr(gw, "_runtime_ready", lambda: None)
    monkeypatch.setattr(gw, "_resolve_model_name", lambda requested: "served-model")
    occupant_in = asyncio.Event()
    release_hold = asyncio.Event()
    ran: list[str] = []

    async def hanging(chat: dict[str, Any]) -> FakeUpstream:
        content = ((chat.get("messages") or [{}])[0] or {}).get("content")
        ran.append(str(content))
        occupant_in.set()
        await release_hold.wait()
        return FakeUpstream(payload=TEXT_PAYLOAD)

    monkeypatch.setattr(gw, "_upstream_chat", hanging)

    async def _run() -> None:
        import httpx
        gw._chat_lock = asyncio.Lock()
        transport = httpx.ASGITransport(app=gw.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as ac:
            first = asyncio.create_task(ac.post("/v1/chat/completions", json={
                "model": "local", "max_tokens": 16,
                "messages": [{"role": "user", "content": "hold-slot"}],
            }))
            await asyncio.wait_for(occupant_in.wait(), timeout=1)
            waiter = asyncio.create_task(ac.post("/v1/chat/completions", json={
                "model": "local", "max_tokens": 8,
                "messages": [{"role": "user", "content": "i-am-waiter"}],
            }))
            await asyncio.sleep(0.05)
            queued = next(row for row in gw._inflight.values() if row.get("status") == "queued")
            cancelled = await ac.post(f"/gateway/requests/{queued['request_id']}/cancel")
            assert cancelled.status_code == 200
            release_hold.set()
            held = await first
            waited = await asyncio.wait_for(waiter, timeout=2)
            assert held.status_code == 200, held.text
            assert waited.status_code == 409, waited.text
            assert waited.json()["error"]["code"] == "request_cancelled"

    asyncio.run(_run())
    assert ran == ["hold-slot"]
    assert not gw._chat_lock.locked()
    assert gw.stats["scheduler"]["active"] == 0
    assert gw.stats["scheduler"]["waiting"] == 0


def test_cancelled_and_completed_paths_release_the_engine_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancel (client gone) and a finished stream both drop active/waiting to 0."""
    monkeypatch.setattr(gw, "_runtime_ready", lambda: None)
    monkeypatch.setattr(gw, "_resolve_model_name", lambda requested: "served-model")
    entered = asyncio.Event()

    async def hanging(chat: dict[str, Any]) -> FakeUpstream:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(gw, "_upstream_chat", hanging)

    async def _run() -> None:
        import httpx
        gw._chat_lock = asyncio.Lock()
        transport = httpx.ASGITransport(app=gw.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as ac:
            pending = asyncio.create_task(ac.post("/v1/messages", json={
                "model": "local", "max_tokens": 16,
                "messages": [{"role": "user", "content": "cancel me"}],
            }))
            await asyncio.wait_for(entered.wait(), timeout=1)
            active = next(row for row in gw._inflight.values() if row.get("status") == "running")
            await ac.post(f"/gateway/requests/{active['request_id']}/cancel")
            result = await asyncio.wait_for(pending, timeout=1)
            assert result.status_code == 409
            assert result.json()["error"]["code"] == "request_cancelled"

    asyncio.run(_run())
    assert not gw._chat_lock.locked()
    assert gw.stats["scheduler"]["active"] == 0
    assert gw.stats["scheduler"]["waiting"] == 0


def test_queue_error_envelope_is_anthropic_only_for_claude() -> None:
    exc = gw.AdmissionRejected("queue full", code="local_queue_full")
    claude = gw._queue_error(exc, {"dialect": "anthropic_messages"})
    chat = gw._queue_error(exc, {"dialect": "chat_completions"})
    assert claude.status_code == 429
    assert claude.body
    claude_body = json.loads(claude.body)
    chat_body = json.loads(chat.body)
    assert claude_body["type"] == "error"
    assert "not a missing model" in claude_body["error"]["message"]
    assert "type" not in chat_body
    assert chat_body["error"]["code"] == "local_queue_full"


def test_budget_clip_injects_system_notice(client: TestClient, captured: dict[str, Any]) -> None:
    r = client.post("/v1/chat/completions", json={
        "model": "local",
        "messages": [{"role": "user", "content": "Reply with exactly: ok"}],
        "max_tokens": 32000,
    })
    assert r.status_code == 200, r.text
    chat = captured["chat"]
    assert chat["max_tokens"] == 4096
    assert chat["messages"][0]["role"] == "system"
    assert gw.BUDGET_NOTICE_MARK in chat["messages"][0]["content"]
    assert "4096" in chat["messages"][0]["content"]
    assert "32000" in chat["messages"][0]["content"]
    assert r.headers["x-localai-budget-clipped"] == "true"
    assert r.headers["x-localai-max-tokens"] == "4096"
    assert r.headers["x-localai-requested-max-tokens"] == "32000"
    assert r.headers["x-localai-profile"] == "production"
    trace = gw.stats["recent_requests"][-1]
    assert trace["budget_clipped"] is True
    assert trace["profile"] == "production"
    assert trace["finish_class"] == "completed"


def test_artifact_promotes_python_file_generation(
    client: TestClient, captured: dict[str, Any],
) -> None:
    r = client.post("/v1/chat/completions", json={
        "model": "local",
        "messages": [{"role": "user", "content": "Write a file named demo.py that prints ok"}],
        "max_tokens": 32000,
        "tools": [{
            "type": "function",
            "function": {"name": "Write", "parameters": {"type": "object"}},
        }],
    })
    assert r.status_code == 200, r.text
    assert captured["chat"]["max_tokens"] == 8192
    assert r.headers["x-localai-profile"] == "artifact"
    trace = gw.stats["recent_requests"][-1]
    assert trace["job_kind"] == "create_file"


def test_artifact_promotes_html_generation(client: TestClient, captured: dict[str, Any]) -> None:
    r = client.post("/v1/chat/completions", json={
        "model": "local",
        "messages": [{"role": "user", "content": "生成一份html，使用svg绘制鹈鹕"}],
        "max_tokens": 32000,
        "tools": [{
            "type": "function",
            "function": {"name": "Write", "parameters": {"type": "object"}},
        }],
    })
    assert r.status_code == 200, r.text
    assert captured["chat"]["max_tokens"] == 8192
    assert r.headers["x-localai-profile"] == "artifact"
    assert r.headers["x-localai-promote-reason"] == "requested_budget"
    assert gw.BUDGET_NOTICE_MARK in captured["chat"]["messages"][0]["content"]
    assert captured["chat"]["chat_template_kwargs"]["enable_thinking"] is False


def test_artifact_not_promoted_for_ordinary_code_turn(
    client: TestClient, captured: dict[str, Any],
) -> None:
    r = client.post("/v1/chat/completions", json={
        "model": "local",
        "messages": [{"role": "user", "content": "fix the null check in foo.py"}],
        "max_tokens": 32000,
        "tools": [{
            "type": "function",
            "function": {"name": "Edit", "parameters": {"type": "object"}},
        }],
    })
    assert r.status_code == 200, r.text
    assert captured["chat"]["max_tokens"] == 4096
    assert r.headers["x-localai-profile"] == "production"
    assert r.headers.get("x-localai-promote-reason") in (None, "")
    assert gw.stats["recent_requests"][-1]["job_kind"] == "other"


def test_explicit_production_header_locks_artifact(
    client: TestClient, captured: dict[str, Any],
) -> None:
    r = client.post("/v1/chat/completions", json={
        "model": "local",
        "messages": [{"role": "user", "content": "生成一份html"}],
        "max_tokens": 32000,
    }, headers={"X-LocalAI-Profile": "production"})
    assert r.status_code == 200, r.text
    assert captured["chat"]["max_tokens"] == 4096
    assert r.headers["x-localai-profile"] == "production"


def test_length_finish_is_budget_exhausted_not_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, captured: dict[str, Any],
) -> None:
    errors_before = gw.stats["errors_total"]
    exhausted_before = int(gw.stats["scheduler"].get("budget_exhausted_total") or 0)

    async def fake_upstream(chat: dict[str, Any]) -> FakeUpstream:
        captured["chat"] = json.loads(json.dumps(chat))
        return FakeUpstream(payload={
            "id": "chatcmpl_len",
            "object": "chat.completion",
            "model": "local",
            "choices": [{
                "index": 0,
                "finish_reason": "length",
                "message": {"role": "assistant", "content": "partial"},
            }],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4096},
        })

    monkeypatch.setattr(gw, "_upstream_chat", fake_upstream)
    r = client.post("/v1/chat/completions", json={
        "model": "local",
        "messages": [{"role": "user", "content": "write a long essay"}],
        "max_tokens": 32000,
    })
    assert r.status_code == 200, r.text
    assert gw.stats["errors_total"] == errors_before
    assert gw.stats["scheduler"]["budget_exhausted_total"] == exhausted_before + 1
    trace = gw.stats["recent_requests"][-1]
    assert trace["finish_reason"] == "length"
    assert trace["finish_class"] == "budget_exhausted"
    assert r.headers["x-localai-finish-class"] == "budget_exhausted"


def test_anthropic_clipped_length_is_max_tokens(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_upstream(chat: dict[str, Any]) -> FakeUpstream:
        return FakeUpstream(payload={
            "id": "chatcmpl_len",
            "object": "chat.completion",
            "model": "local",
            "choices": [{
                "index": 0,
                "finish_reason": "length",
                "message": {"role": "assistant", "content": "partial"},
            }],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4096},
        })

    monkeypatch.setattr(gw, "_upstream_chat", fake_upstream)
    r = client.post("/v1/messages", json={
        "model": "local",
        "max_tokens": 64000,
        "messages": [{"role": "user", "content": "write a long essay"}],
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stop_reason"] == "max_tokens"
    assert r.headers["x-localai-budget-clipped"] == "true"
    assert r.headers["x-localai-max-tokens"] == "4096"


def test_recent_budget_exhaustion_promotes_agent_tool_retry(
    client: TestClient, captured: dict[str, Any],
) -> None:
    headers = {"User-Agent": "claude-cli/2.8.4"}
    body = {
        "model": "local",
        "messages": [{"role": "user", "content": "fix the null check in foo.py"}],
        "max_tokens": 32000,
        "tools": [{
            "type": "function",
            "function": {"name": "Edit", "parameters": {"type": "object"}},
        }],
    }
    first = client.post("/v1/chat/completions", json=body, headers=headers)
    assert first.status_code == 200, first.text
    previous = gw.stats["recent_requests"][-1]
    previous["finish_class"] = "budget_exhausted"
    previous["finish_reason"] = "length"

    second = client.post("/v1/chat/completions", json=body, headers=headers)
    assert second.status_code == 200, second.text
    assert captured["chat"]["max_tokens"] == 8192
    assert second.headers["x-localai-profile"] == "artifact"
    assert second.headers["x-localai-promote-reason"] == "prior_budget_exhausted"


@pytest.mark.asyncio
async def test_trace_finalization_is_idempotent_and_session_aware(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gw, "_flush_stats", lambda: None)

    async def no_metrics() -> dict[str, Any]:
        return {}

    monkeypatch.setattr(gw, "_engine_last_request", no_metrics)
    key = "session_test_idempotent"
    gw.stats["sessions"].pop(key, None)
    trace = {
        "request_id": "req_test_idempotent",
        "session_fingerprint": key,
        "agent": "codex",
        "dialect": "responses",
        "submitted_at": time.time(),
        "finish_reason": "length",
        "input_tokens": 50000,
        "context_pressure": "warning",
        "prefix_fingerprint": "prefix-a",
    }
    await gw._finish_trace(trace, status="completed")
    turn_count = gw.stats["sessions"][key]["turn_count"]
    await gw._finish_trace(trace, status="completed")
    assert gw.stats["sessions"][key]["turn_count"] == turn_count == 1
    assert trace["turn_outcome"] == "incomplete"
    assert trace["continuation_required"] is True
    gw.stats["sessions"].pop(key, None)


def test_task_contract_tracks_turn_and_requires_verified_completion(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    monkeypatch.setattr(task_mod, "_allowed_roots", lambda: [tmp_path.resolve()])
    supervisor = TaskSupervisor(tmp_path / "task-ledger.json")
    monkeypatch.setattr(gw, "_task_supervisor", supervisor)

    created = client.post("/gateway/tasks", json={
        "task_id": "task_http_delivery",
        "workspace_root": str(tmp_path),
        "acceptance_criteria": [
            {"id": "artifact", "kind": "file_min_bytes", "path": "done.txt", "min_bytes": 2},
            {"id": "tests", "kind": "external", "label": "automated tests"},
        ],
    })
    assert created.status_code == 201, created.text

    turn = client.post("/v1/responses", json={
        "model": "local", "input": "finish the task", "max_output_tokens": 64,
    }, headers={"X-LocalAI-Task-ID": "task_http_delivery"})
    assert turn.status_code == 200, turn.text
    assert turn.headers["x-localai-task-id"] == "task_http_delivery"
    assert turn.headers["x-localai-task-state"] == "verifying"
    assert turn.headers["x-localai-task-completion-verified"] == "false"

    blocked = client.post("/gateway/tasks/task_http_delivery/complete", json={
        "reports": [{"criterion_id": "tests", "status": "passed", "evidence": "tests passed"}],
    })
    assert blocked.status_code == 409
    (tmp_path / "done.txt").write_text("ok", encoding="utf-8")
    completed = client.post("/gateway/tasks/task_http_delivery/complete", json={
        "reports": [{"criterion_id": "tests", "status": "passed", "evidence": "tests passed"}],
    })
    assert completed.status_code == 200, completed.text
    assert completed.json()["state"] == "completed"
    assert completed.json()["completion_verified"] is True


def test_header_task_can_be_adopted_and_checkpointed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    monkeypatch.setattr(task_mod, "_allowed_roots", lambda: [tmp_path.resolve()])
    monkeypatch.setattr(gw, "_task_supervisor", TaskSupervisor(tmp_path / "task-ledger.json"))
    turn = client.post("/v1/chat/completions", json={
        "model": "local", "messages": [{"role": "user", "content": "continue"}],
    }, headers={"X-LocalAI-Task-ID": "task_adopt_http"})
    assert turn.status_code == 200

    contract = client.put("/gateway/tasks/task_adopt_http/contract", json={
        "acceptance_criteria": [{"id": "referee", "kind": "external", "label": "CI"}],
    })
    assert contract.status_code == 200, contract.text
    checkpoint = client.post("/gateway/tasks/task_adopt_http/checkpoints", json={
        "kind": "test", "status": "passed", "evidence": "secret log contents",
    })
    assert checkpoint.status_code == 200
    serialized = (tmp_path / "task-ledger.json").read_text(encoding="utf-8")
    assert "secret log contents" not in serialized
    cancelled = client.post("/gateway/tasks/task_adopt_http/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "cancelled"
    blocked = client.post("/v1/chat/completions", json={
        "model": "local", "messages": [{"role": "user", "content": "should not run"}],
    }, headers={"X-LocalAI-Task-ID": "task_adopt_http"})
    assert blocked.status_code == 409
    resumed = client.post("/gateway/tasks/task_adopt_http/resume")
    assert resumed.status_code == 200
    assert resumed.json()["state"] == "active"


def test_nonstream_idempotency_replays_without_second_model_call(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def counted_upstream(_chat: dict[str, Any]) -> FakeUpstream:
        nonlocal calls
        calls += 1
        return FakeUpstream(payload=TEXT_PAYLOAD)

    monkeypatch.setattr(gw, "_upstream_chat", counted_upstream)
    body = {"model": "local", "messages": [{"role": "user", "content": "idempotent"}]}
    headers = {"X-LocalAI-Idempotency-Key": "idem-http-replay"}
    first = client.post("/v1/chat/completions", json=body, headers=headers)
    second = client.post("/v1/chat/completions", json=body, headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert calls == 1
    assert second.headers["x-localai-idempotent-replay"] == "true"
    assert second.headers["x-localai-original-request-id"] == first.headers["x-localai-request-id"]


def test_idempotency_key_conflict_and_restart_safe_failure(client: TestClient) -> None:
    headers = {"X-LocalAI-Idempotency-Key": "idem-http-conflict"}
    first = client.post("/v1/responses", json={"model": "local", "input": "one"}, headers=headers)
    assert first.status_code == 200
    conflict = client.post("/v1/responses", json={"model": "local", "input": "two"}, headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_key_conflict"

    gw._idempotent_results.clear()
    unavailable = client.post(
        "/v1/responses", json={"model": "local", "input": "one"}, headers=headers,
    )
    assert unavailable.status_code == 409
    assert unavailable.json()["error"]["code"] == "idempotency_result_unavailable"


def test_stream_idempotency_is_explicitly_rejected(client: TestClient) -> None:
    response = client.post("/v1/responses", json={
        "model": "local", "input": "stream", "stream": True,
    }, headers={"X-LocalAI-Idempotency-Key": "idem-stream"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "idempotency_stream_not_supported"


def test_corrupt_task_ledger_degrades_stats_without_overwrite(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    ledger = tmp_path / "task-ledger.json"
    ledger.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(gw, "_task_supervisor", TaskSupervisor(ledger))
    response = client.get("/gateway/stats")
    assert response.status_code == 200
    health = response.json()["task_supervisor"]
    assert health["enabled"] is False
    assert "refusing to overwrite" in health["error"]
    assert ledger.read_text(encoding="utf-8") == "{broken"
