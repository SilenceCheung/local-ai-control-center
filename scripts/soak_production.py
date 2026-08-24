#!/usr/bin/env python3
"""User-run 2h/8h mixed-protocol production soak.

The implementation turn must not run this script automatically. It writes a
machine-readable result under data/soak/ and exits non-zero on any gate failure.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8080"


def _request(client: httpx.Client, turn: int, alias: str) -> tuple[str, httpx.Response]:
    kind = ("chat", "responses", "messages")[turn % 3]
    prompt = f"Production soak turn {turn}. Reply with exactly: ok-{turn}"
    if kind == "responses":
        return kind, client.post(ORIGIN + "/v1/responses", json={
            "model": alias, "input": prompt, "max_output_tokens": 32,
        }, headers={"User-Agent": "local-ai-soak-responses"})
    if kind == "messages":
        return kind, client.post(ORIGIN + "/v1/messages", json={
            "model": alias, "max_tokens": 32,
            "messages": [{"role": "user", "content": prompt}],
        }, headers={"User-Agent": "claude-cli/local-ai-soak", "anthropic-version": "2023-06-01"})
    return kind, client.post(ORIGIN + "/v1/chat/completions", json={
        "model": alias, "max_tokens": 32,
        "messages": [{"role": "user", "content": prompt}],
    }, headers={"User-Agent": "opencode/local-ai-soak"})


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
    with httpx.Client(timeout=httpx.Timeout(300, connect=5), trust_env=False) as client:
        models = client.get(ORIGIN + "/v1/models").json()
        alias = str((models.get("data") or [{}])[0].get("id") or "local")
        turn = 0
        while time.monotonic() < deadline:
            turn += 1
            before = time.perf_counter()
            try:
                kind, response = _request(client, turn, alias)
                elapsed = round(time.perf_counter() - before, 3)
                latencies.append(elapsed)
                body = response.json()
                error = body.get("error") if isinstance(body, dict) else None
                rows.append({
                    "turn": turn, "protocol": kind, "status": response.status_code,
                    "elapsed_s": elapsed, "request_id": response.headers.get("x-localai-request-id"),
                    "error": error,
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
    failed = [row for row in rows if row.get("status") != 200]
    scheduler = final_stats.get("scheduler") or {}
    gate = (
        bool(rows) and not failed and health_failures == 0
        and int(scheduler.get("active") or 0) == 0
        and int(scheduler.get("waiting") or 0) == 0
    )
    result = {
        "schema_version": 1, "started_at": started, "finished_at": time.time(),
        "requested_hours": args.hours, "turns": len(rows), "failures": len(failed),
        "health_failures": health_failures,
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
