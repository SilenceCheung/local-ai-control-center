#!/usr/bin/env python3
"""L2-adjacent serial chat soak. Not a production signature.

Use scripts/productivity_matrix.py + docs/AGENT-PRODUCTIVITY-EVIDENCE.md
for agent-productivity acceptance. This script does not start or stop Runtime.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.core.config import load_config  # noqa: E402

GATEWAY = "http://127.0.0.1:8080"
TURNS = 20
OUT = ROOT / "docs" / "SOAK-EVIDENCE-2026-08-23.md"


def _alias() -> str:
    return str(load_config().get("api", {}).get("alias") or "Qwen3.8-27B-4bit")


def _runtime_up() -> bool:
    try:
        h = httpx.get(GATEWAY + "/health", timeout=2, trust_env=False).json()
    except (httpx.HTTPError, ValueError):
        return False
    return h.get("runtime", {}).get("status") == "running"


def _wait_empty(timeout_s: float = 180.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            stats = httpx.get(GATEWAY + "/gateway/stats", timeout=2, trust_env=False).json()
        except (httpx.HTTPError, ValueError):
            return
        sched = stats.get("scheduler") or {}
        if int(sched.get("active") or 0) == 0 and int(sched.get("waiting") or 0) == 0:
            return
        time.sleep(0.4)
    raise SystemExit("gateway slot was not empty; refuse to start soak")


def main() -> int:
    if not _runtime_up():
        OUT.write_text(
            "# Serial soak evidence — skipped\n\n"
            "Date: 2026-08-23\n\n"
            "Runtime was not running. This script does not Start or Stop 27B.\n"
            "Re-run after the user starts the official DFlash2 recipe.\n",
            encoding="utf-8",
        )
        print("skipped: runtime down")
        return 0

    _wait_empty()
    alias = _alias()
    rows: list[dict[str, object]] = []
    codes = {429: 0, 200: 0}
    with httpx.Client(timeout=httpx.Timeout(180.0, connect=5.0), trust_env=False) as c:
        for i in range(TURNS):
            t0 = time.perf_counter()
            r = c.post(
                GATEWAY + "/v1/chat/completions",
                json={
                    "model": alias,
                    "messages": [{"role": "user", "content": f"Reply with exactly: ok{i}"}],
                    "max_tokens": 16,
                    "temperature": 0,
                    "stream": False,
                },
                headers={"User-Agent": "local-ai-soak"},
            )
            elapsed = round(time.perf_counter() - t0, 3)
            body = {}
            try:
                body = r.json()
            except ValueError:
                body = {"raw": r.text[:200]}
            err = (body.get("error") or {}) if isinstance(body, dict) else {}
            codes[r.status_code] = codes.get(r.status_code, 0) + 1
            rows.append({
                "turn": i + 1,
                "status": r.status_code,
                "code": err.get("code"),
                "elapsed_s": elapsed,
            })
            if r.status_code == 429:
                break
            _wait_empty(timeout_s=90)

    stats = {}
    try:
        stats = httpx.get(GATEWAY + "/gateway/stats", timeout=2, trust_env=False).json()
    except (httpx.HTTPError, ValueError):
        pass
    sched = stats.get("scheduler") or {}
    zero_429 = codes.get(429, 0) == 0 and codes.get(200, 0) == TURNS
    md = [
        "# Serial soak evidence",
        "",
        "Date: 2026-08-23",
        f"Alias: `{alias}`",
        f"Turns requested: {TURNS}",
        f"HTTP 200: {codes.get(200, 0)}",
        f"HTTP 429: {codes.get(429, 0)}",
        f"Scheduler after: active={sched.get('active')} waiting={sched.get('waiting')} "
        f"last_reject={sched.get('last_reject_code')}",
        "",
        "| turn | status | code | elapsed_s |",
        "|---|---:|---|---:|",
    ]
    for row in rows:
        md.append(f"| {row['turn']} | {row['status']} | {row['code'] or ''} | {row['elapsed_s']} |")
    md.extend([
        "",
        f"**Gate:** 20 serial turns with zero 429: {'PASS' if zero_429 else 'FAIL'}",
        "",
        "This is L2-adjacent only. It is not a production-agent signature.",
        "Use `scripts/productivity_matrix.py` → `docs/AGENT-PRODUCTIVITY-EVIDENCE.md`.",
        "",
        "Hard cancel (Metal interrupt) was not claimed. Soft cancel remains best-effort.",
        "",
    ])
    OUT.write_text("\n".join(md), encoding="utf-8")
    print(json.dumps({"ok": zero_429, "codes": codes, "out": str(OUT)}, ensure_ascii=False))
    return 0 if zero_429 else 2


if __name__ == "__main__":
    raise SystemExit(main())
