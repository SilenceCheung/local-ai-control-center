#!/usr/bin/env python3
"""User-run 2h/8h mixed-protocol production soak.

The implementation turn must not run this script automatically. It writes a
machine-readable result under data/soak/ and exits non-zero on any gate failure.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.core.runtime_identity import runtime_identity  # noqa: E402

ORIGIN = "http://127.0.0.1:8080"


FILLER = "context-health-marker:" + ("0123456789abcdef" * 256)


def _request(
    client: httpx.Client,
    turn: int,
    alias: str,
    histories: dict[str, list[dict[str, str]]],
) -> tuple[str, str, httpx.Response]:
    kind = ("chat", "responses", "messages")[turn % 3]
    expected = f"ok-{turn}"
    prompt = (
        f"Production soak turn {turn}. Reply with exactly: {expected}\n"
        f"{FILLER}"
    )
    history = histories[kind]
    messages = [*history, {"role": "user", "content": prompt}]
    if kind == "responses":
        return kind, expected, client.post(ORIGIN + "/v1/responses", json={
            "model": alias, "input": messages, "max_output_tokens": 64,
        }, headers={"User-Agent": "local-ai-soak-responses"})
    if kind == "messages":
        return kind, expected, client.post(ORIGIN + "/v1/messages", json={
            "model": alias, "max_tokens": 64, "messages": messages,
        }, headers={"User-Agent": "claude-cli/local-ai-soak", "anthropic-version": "2023-06-01"})
    return kind, expected, client.post(ORIGIN + "/v1/chat/completions", json={
        "model": alias, "max_tokens": 64, "messages": messages,
    }, headers={"User-Agent": "opencode/local-ai-soak"})


def _response_text(kind: str, body: dict[str, Any]) -> str:
    if kind == "responses":
        return str(body.get("output_text") or "")
    if kind == "messages":
        return "".join(
            str(item.get("text") or "")
            for item in (body.get("content") or [])
            if isinstance(item, dict) and item.get("type") == "text"
        )
    choice = (body.get("choices") or [{}])[0]
    message = choice.get("message") if isinstance(choice, dict) else {}
    return str((message or {}).get("content") or "")


def _terminal(kind: str, body: dict[str, Any]) -> str | None:
    if kind == "responses":
        return str(body.get("status") or "") or None
    if kind == "messages":
        return str(body.get("stop_reason") or "") or None
    choice = (body.get("choices") or [{}])[0]
    return str(choice.get("finish_reason") or "") or None if isinstance(choice, dict) else None


def _compact(history: list[dict[str, str]], turn: int) -> list[dict[str, str]]:
    # This script emulates a client-side compact operation. The gateway never
    # deletes tool/history state itself.
    tail = history[-8:]
    return [
        {"role": "user", "content": f"Compacted production-soak history through turn {turn}."},
        {"role": "assistant", "content": "Compaction checkpoint acknowledged."},
        *tail,
    ]


def _git_commit() -> str | None:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
            text=True, timeout=5, check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=float, choices=(2.0, 8.0), required=True)
    parser.add_argument("--interval-s", type=float, default=5.0)
    args = parser.parse_args()
    deadline = time.monotonic() + args.hours * 3600
    output_dir = ROOT / "data" / "soak"
    output_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    rows: list[dict[str, Any]] = []
    latencies: list[float] = []
    health_failures = 0
    semantic_failures = 0
    compactions = 0
    histories: dict[str, list[dict[str, str]]] = {
        "chat": [], "responses": [], "messages": [],
    }
    with httpx.Client(timeout=httpx.Timeout(300, connect=5), trust_env=False) as client:
        models = client.get(ORIGIN + "/v1/models").json()
        model_row = (models.get("data") or [{}])[0]
        alias = str(model_row.get("id") or "local")
        turn = 0
        while time.monotonic() < deadline:
            turn += 1
            before = time.perf_counter()
            try:
                kind, expected, response = _request(client, turn, alias, histories)
                elapsed = round(time.perf_counter() - before, 3)
                latencies.append(elapsed)
                body = response.json()
                error = body.get("error") if isinstance(body, dict) else None
                text = _response_text(kind, body) if isinstance(body, dict) else ""
                terminal = _terminal(kind, body) if isinstance(body, dict) else None
                semantic_ok = (
                    response.status_code == 200
                    and expected in text
                    and terminal not in {"incomplete", "max_tokens", "length"}
                )
                if not semantic_ok:
                    semantic_failures += 1
                if response.status_code == 200 and text:
                    histories[kind].extend([
                        {"role": "user", "content": (
                            f"Production soak turn {turn}. Reply with exactly: {expected}\n{FILLER}"
                        )},
                        {"role": "assistant", "content": text},
                    ])
                compact_now = response.headers.get("x-localai-compaction-recommended") == "true"
                if compact_now:
                    histories[kind] = _compact(histories[kind], turn)
                    compactions += 1
                rows.append({
                    "turn": turn, "protocol": kind, "status": response.status_code,
                    "elapsed_s": elapsed, "request_id": response.headers.get("x-localai-request-id"),
                    "terminal": terminal, "semantic_ok": semantic_ok,
                    "context_usage": response.headers.get("x-localai-context-usage"),
                    "context_pressure": response.headers.get("x-localai-context-pressure"),
                    "compacted": compact_now, "error": error,
                })
            except (httpx.HTTPError, ValueError) as exc:
                rows.append({"turn": turn, "status": 0, "error": str(exc)})
            try:
                health = client.get(ORIGIN + "/health").json()
                if health.get("runtime", {}).get("http_healthy") is not True:
                    health_failures += 1
            except (httpx.HTTPError, ValueError):
                health_failures += 1
            time.sleep(max(0.0, args.interval_s))
        final_stats = client.get(ORIGIN + "/gateway/stats").json()
    failed = [row for row in rows if row.get("status") != 200 or not row.get("semantic_ok")]
    scheduler = final_stats.get("scheduler") or {}
    gate = (
        bool(rows) and not failed and semantic_failures == 0 and health_failures == 0
        and int(scheduler.get("active") or 0) == 0
        and int(scheduler.get("waiting") or 0) == 0
    )
    result = {
        "schema_version": 2, "started_at": started, "finished_at": time.time(),
        "git_commit": _git_commit(), "alias": alias,
        "runtime_identity": runtime_identity(),
        "recommended_context_tokens": model_row.get("context_window"),
        "hard_context_tokens": model_row.get("hard_context_window"),
        "requested_hours": args.hours, "turns": len(rows), "failures": len(failed),
        "semantic_failures": semantic_failures, "health_failures": health_failures,
        "client_compactions": compactions,
        "latency_p50_s": statistics.median(latencies) if latencies else None,
        "latency_p95_s": sorted(latencies)[max(0, int(len(latencies) * 0.95) - 1)] if latencies else None,
        "scheduler_final": scheduler, "passed": gate, "rows": rows,
    }
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(started))
    target = output_dir / f"production-{int(args.hours)}h-{stamp}.json"
    target.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"passed": gate, "turns": len(rows), "failures": len(failed), "output": str(target)}, ensure_ascii=False))
    return 0 if gate else 2


if __name__ == "__main__":
    raise SystemExit(main())
