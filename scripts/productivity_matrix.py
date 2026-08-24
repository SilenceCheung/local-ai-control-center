#!/usr/bin/env python3
"""L0–L6 agent productivity matrix. Never Starts or Stops Runtime.

L6 is the create-file job-stability class (empty dir → Write lands a file).
HTML is one instance, not the definition. It does not change L5 / v0.5.1.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.core.config import load_config  # noqa: E402
from backend.core.state import read_state  # noqa: E402
from backend.core.runtime_identity import runtime_identity  # noqa: E402
from backend.job_stability import JOB_CASES, judge_landed, live_cases  # noqa: E402

GATEWAY = "http://127.0.0.1:8080"
OUT = ROOT / "docs" / "AGENT-PRODUCTIVITY-EVIDENCE.md"
YARD = ROOT / "backend" / "tests" / "fixtures" / "agent_yard"
VENV_PY = ROOT / ".venv" / "bin" / "python"
P0_CLIENTS = ("claude-code", "codex", "grok", "opencode")


def _alias() -> str:
    return str(load_config().get("api", {}).get("alias") or "Qwen3.8-27B-4bit")


def _python() -> str:
    return str(VENV_PY) if VENV_PY.is_file() else sys.executable


def _health() -> dict[str, Any]:
    try:
        return httpx.get(GATEWAY + "/health", timeout=2, trust_env=False).json()
    except (httpx.HTTPError, ValueError):
        return {}


def _runtime_up(health: dict[str, Any] | None = None) -> bool:
    blob = health if health is not None else _health()
    runtime = blob.get("runtime") if isinstance(blob, dict) else None
    if isinstance(runtime, dict):
        return runtime.get("status") == "running"
    return False


def _stats() -> dict[str, Any]:
    try:
        return httpx.get(GATEWAY + "/gateway/stats", timeout=2, trust_env=False).json()
    except (httpx.HTTPError, ValueError):
        return {}


HARD_CANCEL_S = 10.0
ENGINE = "http://127.0.0.1:18080"


def _wait_empty(timeout_s: float = 180.0) -> bool:
    return _wait_empty_s(timeout_s) is not None


def _wait_empty_s(timeout_s: float = 180.0) -> float | None:
    started = time.perf_counter()
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        sched = (_stats().get("scheduler") or {})
        try:
            if int(sched.get("active") or 0) == 0 and int(sched.get("waiting") or 0) == 0:
                return round(time.perf_counter() - started, 3)
        except (TypeError, ValueError):
            return round(time.perf_counter() - started, 3)
        time.sleep(0.2)
    return None


def _inflight() -> list[dict[str, Any]]:
    rows = _stats().get("inflight_requests") or []
    return [row for row in rows if isinstance(row, dict)]


def _engine_busy() -> bool | None:
    try:
        response = httpx.get(ENGINE + "/metrics", timeout=1.5, trust_env=False)
    except httpx.HTTPError:
        return None
    text = response.text.lower()
    if "current_request" in text and any(
        token in text for token in ("decode", "prefill", "generating", "running")
    ):
        return True
    if '"status": "ok"' in text or response.status_code == 404:
        return False
    return None


def _cancel(client: httpx.Client, request_id: str | None) -> bool:
    if not request_id:
        return False
    try:
        response = client.post(GATEWAY + f"/gateway/requests/{request_id}/cancel")
    except httpx.HTTPError:
        return False
    return response.status_code == 200


def _phase_status(slot_clear_s: float | None, *, required: bool) -> str:
    if slot_clear_s is None:
        return "fail" if required else "slow"
    if slot_clear_s <= HARD_CANCEL_S:
        return "pass"
    return "slow" if not required else "fail"


def _phase_queued(alias: str) -> dict[str, Any]:
    if not _wait_empty(timeout_s=60):
        return {"phase": "queued", "status": "fail", "detail": "slot not empty"}
    occupant: dict[str, Any] = {}
    waiter: dict[str, Any] = {}
    first_chunk = threading.Event()

    def occupy() -> None:
        try:
            with httpx.Client(timeout=httpx.Timeout(180.0, connect=5.0), trust_env=False) as client:
                with client.stream("POST", GATEWAY + "/v1/chat/completions", json={
                    "model": alias,
                    "messages": [{"role": "user", "content": "Count slowly from 1 to 80, one number per line."}],
                    "max_tokens": 160,
                    "stream": True,
                }, headers={"User-Agent": "local-ai-l5-occupant"}) as stream:
                    occupant["id"] = stream.headers.get("x-localai-request-id")
                    for _ in stream.iter_bytes():
                        first_chunk.set()
        except httpx.HTTPError as exc:
            occupant["error"] = str(exc)[:160]
            first_chunk.set()

    def wait() -> None:
        try:
            with httpx.Client(timeout=httpx.Timeout(180.0, connect=5.0), trust_env=False) as client:
                response = client.post(
                    GATEWAY + "/v1/chat/completions",
                    json={
                        "model": alias,
                        "messages": [{"role": "user", "content": "Reply with exactly: waiter-ok"}],
                        "max_tokens": 8,
                        "stream": False,
                    },
                    headers={"User-Agent": "local-ai-l5-waiter"},
                )
                waiter["status"] = response.status_code
                try:
                    waiter["body"] = response.json()
                except ValueError:
                    waiter["body"] = {}
        except httpx.HTTPError as exc:
            waiter["error"] = str(exc)[:160]

    occ_thread = threading.Thread(target=occupy, daemon=True)
    occ_thread.start()
    if not first_chunk.wait(30):
        return {"phase": "queued", "status": "fail", "detail": "occupant never started"}
    wait_thread = threading.Thread(target=wait, daemon=True)
    wait_thread.start()
    queued_id = None
    deadline = time.time() + 20
    while time.time() < deadline:
        for row in _inflight():
            if row.get("status") == "queued" and row.get("request_id") != occupant.get("id"):
                queued_id = row.get("request_id")
                break
        if queued_id:
            break
        time.sleep(0.15)
    t0 = time.perf_counter()
    with httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0), trust_env=False) as client:
        cancel_ok = _cancel(client, queued_id)
        occupant_still = any(
            row.get("request_id") == occupant.get("id") and row.get("status") == "running"
            for row in _inflight()
        )
        _cancel(client, occupant.get("id"))
    wait_thread.join(timeout=20)
    occ_thread.join(timeout=20)
    slot_clear_s = _wait_empty_s(60)
    waiter_body = waiter.get("body") if isinstance(waiter.get("body"), dict) else {}
    err = waiter_body.get("error") if isinstance(waiter_body.get("error"), dict) else {}
    waiter_code = err.get("code")
    occupant_survived = bool(occupant_still)
    ok = (
        cancel_ok
        and occupant_survived
        and waiter_code == "request_cancelled"
        and slot_clear_s is not None
    )
    return {
        "phase": "queued",
        "status": "pass" if ok else "fail",
        "cancel_ok": cancel_ok,
        "queued_id": queued_id,
        "occupant_id": occupant.get("id"),
        "occupant_survived": occupant_survived,
        "waiter_status": waiter.get("status"),
        "waiter_code": waiter_code,
        "slot_clear_s": slot_clear_s,
        "cancel_to_clear_s": round(time.perf_counter() - t0, 3),
        "hard_enough": bool(slot_clear_s is not None and slot_clear_s <= HARD_CANCEL_S),
    }


def _phase_prefill(alias: str) -> dict[str, Any]:
    if not _wait_empty(timeout_s=90):
        return {"phase": "prefill", "status": "fail", "detail": "slot not empty"}
    prefix = f"{uuid.uuid4().hex} " + ("token " * 20000)
    req_id = None
    t0 = None
    with httpx.Client(timeout=httpx.Timeout(180.0, connect=5.0), trust_env=False) as client:
        try:
            with client.stream("POST", GATEWAY + "/v1/chat/completions", json={
                "model": alias,
                "messages": [{"role": "user", "content": prefix}],
                "max_tokens": 16,
                "stream": True,
            }, headers={"User-Agent": "local-ai-l5-prefill"}) as stream:
                req_id = stream.headers.get("x-localai-request-id")
                t0 = time.perf_counter()
                cancel_ok = _cancel(client, req_id)
                stream.close()
        except httpx.HTTPError as exc:
            return {"phase": "prefill", "status": "fail", "detail": str(exc)[:160]}
    slot_clear_s = _wait_empty_s(180)
    engine_busy = _engine_busy()
    status = _phase_status(slot_clear_s, required=False)
    if slot_clear_s is None:
        status = "slow"
    return {
        "phase": "prefill",
        "status": status,
        "cancel_ok": cancel_ok,
        "request_id": req_id,
        "slot_clear_s": slot_clear_s,
        "cancel_to_clear_s": None if t0 is None else round(time.perf_counter() - t0, 3),
        "engine_busy": engine_busy,
        "hard_enough": bool(slot_clear_s is not None and slot_clear_s <= HARD_CANCEL_S and engine_busy is not True),
        "note": "20K unique prefix; Metal 10s hard stop is not claimed if status=slow.",
    }


def _phase_decode(alias: str) -> dict[str, Any]:
    if not _wait_empty(timeout_s=90):
        return {"phase": "decode", "status": "fail", "detail": "slot not empty"}
    req_id = None
    cancel_ok = False
    t0 = None
    with httpx.Client(timeout=httpx.Timeout(180.0, connect=5.0), trust_env=False) as client:
        try:
            with client.stream("POST", GATEWAY + "/v1/chat/completions", json={
                "model": alias,
                "messages": [{"role": "user", "content": "Write a long list of integers, one per line."}],
                "max_tokens": 256,
                "stream": True,
            }, headers={"User-Agent": "local-ai-l5-decode"}) as stream:
                req_id = stream.headers.get("x-localai-request-id")
                stream.iter_bytes().__next__()
                t0 = time.perf_counter()
                cancel_ok = _cancel(client, req_id)
                stream.close()
        except (httpx.HTTPError, StopIteration) as exc:
            return {"phase": "decode", "status": "fail", "detail": str(exc)[:160]}
    slot_clear_s = _wait_empty_s(180)
    engine_busy = _engine_busy()
    status = _phase_status(slot_clear_s, required=False)
    if slot_clear_s is None:
        status = "slow"
    return {
        "phase": "decode",
        "status": status,
        "cancel_ok": cancel_ok,
        "request_id": req_id,
        "slot_clear_s": slot_clear_s,
        "cancel_to_clear_s": None if t0 is None else round(time.perf_counter() - t0, 3),
        "engine_busy": engine_busy,
        "hard_enough": bool(slot_clear_s is not None and slot_clear_s <= HARD_CANCEL_S and engine_busy is not True),
        "note": "Cancel after first SSE chunk. Metal 10s hard stop is not claimed if status=slow.",
    }


def _which(names: list[str]) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    extras = [
        Path.home() / ".local/node/bin/ccb",
        Path.home() / ".local/node/bin/claude",
        Path.home() / ".local/bin/claude",
        Path.home() / ".local/bin/ccb",
    ]
    for path in extras:
        if path.is_file() and os.access(path, os.X_OK):
            if any(token in path.name for token in names) or (
                "claude" in names and path.name in {"ccb", "claude"}
            ):
                return str(path)
    return None


def level0() -> dict[str, Any]:
    health = _health()
    state = read_state()
    launch = state.launch_config if isinstance(state.launch_config, dict) else {}
    dflash = launch.get("dflash") if isinstance(launch.get("dflash"), dict) else {}
    runtime_up = _runtime_up(health)
    ok = bool(
        runtime_up
        and state.status == "running"
        and (launch.get("target_model") or state.target_model)
    )
    return {
        "level": "L0",
        "status": "pass" if ok else ("skipped" if not runtime_up else "fail"),
        "runtime": state.status,
        "target": launch.get("target_model") or state.target_model,
        "draft": launch.get("draft_model") or state.draft_model,
        "draft_quant": dflash.get("draft_quant"),
        "mode": launch.get("mode") or state.mode,
        "detail": "Runtime not running; matrix does not Start 27B" if not runtime_up else None,
    }


def level1() -> dict[str, Any]:
    cmd = [
        _python(), "-m", "pytest", "-q",
        "backend/tests/test_compat.py",
        "backend/tests/test_gateway_http.py",
        "backend/tests/test_agent_contracts.py",
        "backend/tests/test_job_stability.py",
    ]
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    return {
        "level": "L1",
        "status": "pass" if proc.returncode == 0 else "fail",
        "returncode": proc.returncode,
        "tail": (proc.stdout + proc.stderr)[-800:],
    }


def level2() -> dict[str, Any]:
    if not _runtime_up():
        return {"level": "L2", "status": "skipped", "detail": "runtime down"}
    if not _wait_empty():
        return {"level": "L2", "status": "fail", "detail": "slot not empty"}
    proc = subprocess.run(
        [_python(), "-m", "pytest", "-q", "backend/tests/test_agent_loop.py"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    return {
        "level": "L2",
        "status": "pass" if proc.returncode == 0 else "fail",
        "returncode": proc.returncode,
        "tail": (proc.stdout + proc.stderr)[-800:],
    }


def _client_binaries() -> dict[str, str | None]:
    return {
        "claude-code": _which(["claude", "ccb"]),
        "codex": _which(["codex"]),
        "grok": _which(["grok"]),
        "opencode": _which(["opencode"]),
    }


def _referee(workdir: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [_python(), "-m", "pytest", "-q", "test_yard.py"],
        cwd=str(workdir),
        capture_output=True,
        text=True,
    )
    return {
        "returncode": proc.returncode,
        "passed": proc.returncode == 0,
        "tail": (proc.stdout + proc.stderr)[-400:],
    }


def _copy_yard() -> Path:
    dest = Path(tempfile.mkdtemp(prefix="lacc-yard-"))
    shutil.copytree(YARD, dest, dirs_exist_ok=True)
    return dest


def _drive_client(name: str, binary: str, workdir: Path) -> dict[str, Any]:
    alias = _alias()
    task = (workdir / "TASK.md").read_text(encoding="utf-8")
    env = os.environ.copy()
    env["LOCAL_AI_KEY"] = "local"
    timeout_s = 420
    if name == "claude-code":
        env.update({
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:8080",
            "ANTHROPIC_API_KEY": "local",
            "ANTHROPIC_MODEL": alias,
            "CLAUDE_CONFIG_DIR": str(workdir / ".claude-home"),
        })
        cmd = [
            binary, "--bare", "-p", task,
            "--allowedTools", "Read,Edit,Bash",
            "--dangerously-skip-permissions",
            "--output-format", "json",
            "--model", alias,
        ]
    elif name == "grok":
        cmd = [
            binary, "-p", task, "-m", "local-qwen",
            "--always-approve", "--cwd", str(workdir),
        ]
    elif name == "opencode":
        cmd = [
            binary, "run", "--dir", str(workdir),
            "-m", "local-ai/qwen3.8-27b-local",
            "--format", "json", task,
        ]
    elif name == "codex":
        cmd = [
            binary, "exec",
            "-c", 'model_provider="localai"',
            "-c", (
                'model_providers.localai={name="Local AI", '
                'base_url="http://127.0.0.1:8080/v1", '
                'env_key="LOCAL_AI_KEY", wire_api="responses"}'
            ),
            "-c", f'model="{alias}"',
            "--skip-git-repo-check",
            task,
        ]
    else:
        return {"status": "skipped", "detail": f"no driver for {name}"}
    if not _wait_empty(timeout_s=180):
        return {"status": "fail", "detail": "slot not empty before client"}
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(workdir),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return {"status": "fail", "binary": binary, "detail": f"timeout {timeout_s}s"}
    except OSError as exc:
        return {"status": "fail", "binary": binary, "detail": str(exc)}
    referee = _referee(workdir)
    status = "pass" if referee["passed"] else "fail"
    return {
        "status": status,
        "binary": binary,
        "returncode": proc.returncode,
        "referee": referee,
        "tail": (proc.stdout + proc.stderr)[-500:],
    }


def level3() -> dict[str, Any]:
    bins = _client_binaries()
    if not _runtime_up():
        return {
            "level": "L3",
            "status": "skipped",
            "detail": "runtime down",
            "clients": {
                k: {"status": "client_missing" if not v else "present_unrun", "binary": v}
                for k, v in bins.items()
            },
        }
    results: dict[str, Any] = {}
    for name in P0_CLIENTS:
        path = bins.get(name)
        if not path:
            results[name] = {"status": "client_missing"}
            continue
        workdir = _copy_yard()
        results[name] = _drive_client(name, path, workdir)
        _wait_empty(timeout_s=180)
    statuses = [row.get("status") for row in results.values()]
    if all(s == "client_missing" for s in statuses):
        overall = "skipped"
        detail = "all P0 clients client_missing; L3 cannot sign"
    elif any(s == "pass" for s in statuses) and not any(s == "fail" for s in statuses):
        overall = "pass"
        detail = None
    elif any(s == "pass" for s in statuses):
        overall = "fail"
        detail = "mixed: at least one installed client failed the yard"
    else:
        overall = "fail"
        detail = "installed clients did not complete the yard"
    return {"level": "L3", "status": overall, "detail": detail, "clients": results}


def level4() -> dict[str, Any]:
    if not _runtime_up():
        return {"level": "L4", "status": "skipped", "detail": "runtime down"}
    if not _wait_empty():
        return {"level": "L4", "status": "fail", "detail": "slot not empty"}
    alias = _alias()
    rows: list[dict[str, Any]] = []
    started = time.time()
    timeout_count = 0
    full_count = 0
    ok_count = 0
    with httpx.Client(timeout=httpx.Timeout(180.0, connect=5.0), trust_env=False) as client:
        for i in range(20):
            t0 = time.perf_counter()
            try:
                response = client.post(
                    GATEWAY + "/v1/chat/completions",
                    json={
                        "model": alias,
                        "messages": [{"role": "user", "content": f"Reply with exactly: ok{i}"}],
                        "max_tokens": 16,
                        "temperature": 0,
                        "stream": False,
                    },
                    headers={"User-Agent": "local-ai-productivity-l4"},
                )
            except httpx.HTTPError as exc:
                rows.append({"turn": i + 1, "status": 0, "error": str(exc)[:160]})
                break
            elapsed = round(time.perf_counter() - t0, 3)
            body: dict[str, Any] = {}
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    body = parsed
            except ValueError:
                body = {}
            err = body.get("error") if isinstance(body.get("error"), dict) else {}
            code = err.get("code")
            if response.status_code == 200:
                ok_count += 1
            elif response.status_code == 429 and code == "local_queue_timeout":
                timeout_count += 1
            elif response.status_code == 429 and code == "local_queue_full":
                full_count += 1
            rows.append({
                "turn": i + 1,
                "status": response.status_code,
                "code": code,
                "elapsed_s": elapsed,
            })
            if response.status_code == 429 and code == "local_queue_timeout":
                break
            _wait_empty(timeout_s=90)
    elapsed_wall = round(time.time() - started, 1)
    ok = ok_count == 20 and timeout_count == 0
    return {
        "level": "L4",
        "status": "pass" if ok else "fail",
        "ok": ok_count,
        "queue_full": full_count,
        "queue_timeout": timeout_count,
        "wall_s": elapsed_wall,
        "rows": rows,
        "note": "20 serial completions is a session-stability gate, not a production signature.",
    }


def level5() -> dict[str, Any]:
    if not _runtime_up():
        return {"level": "L5", "status": "skipped", "detail": "runtime down"}
    if not _wait_empty():
        return {"level": "L5", "status": "fail", "detail": "slot not empty"}
    alias = _alias()
    queued = _phase_queued(alias)
    prefill = _phase_prefill(alias)
    decode = _phase_decode(alias)
    followup_ok = False
    try:
        with httpx.Client(timeout=httpx.Timeout(60.0, connect=5.0), trust_env=False) as client:
            if not _wait_empty(timeout_s=90):
                return {
                    "level": "L5",
                    "status": "fail",
                    "detail": "slot occupied after cancel phases",
                    "phases": {"queued": queued, "prefill": prefill, "decode": decode},
                }
            follow = client.post(GATEWAY + "/v1/chat/completions", json={
                "model": alias,
                "messages": [{"role": "user", "content": "Reply with exactly: ok"}],
                "max_tokens": 8,
                "temperature": 0,
                "stream": False,
            }, headers={"User-Agent": "local-ai-l5-follow"})
            followup_ok = follow.status_code == 200
    except httpx.HTTPError as exc:
        return {"level": "L5", "status": "fail", "detail": str(exc)[:200]}
    mem = ROOT / "data" / "response_memory.json"
    persist_ok = True
    if mem.is_file():
        try:
            json.loads(mem.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            persist_ok = False
    hard_cancel = all(row.get("hard_enough") for row in (queued, prefill, decode))
    soft_ok = queued.get("status") == "pass" and followup_ok and persist_ok
    detail = (
        "queued/prefill/decode cancel measured. "
        + ("Metal 10s hard stop observed." if hard_cancel else "Metal 10s hard stop is not claimed.")
    )
    return {
        "level": "L5",
        "status": "pass" if soft_ok else "fail",
        "followup_ok": followup_ok,
        "response_memory_present": mem.is_file(),
        "response_memory_valid": persist_ok,
        "hard_cancel": "pass" if hard_cancel else "not_claimed",
        "phases": {"queued": queued, "prefill": prefill, "decode": decode},
        "detail": detail,
        "note": "Soft cancel + follow-up 200 signs L5. Prefill/decode >10s is slow, not a fake hard cancel.",
    }


def _run_create_file_case(case: dict[str, Any], binary: str) -> dict[str, Any]:
    workdir = Path(tempfile.mkdtemp(prefix=f"lacc-job-{case['id']}-"))
    alias = _alias()
    env = os.environ.copy()
    env.update({
        "LOCAL_AI_KEY": "local",
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:8080",
        "ANTHROPIC_API_KEY": "local",
        "ANTHROPIC_MODEL": alias,
        "CLAUDE_CONFIG_DIR": str(workdir / ".claude-home"),
    })
    cmd = [
        binary, "--bare", "-p", str(case["prompt"]),
        "--allowedTools", "Read,Write,Edit,Bash",
        "--dangerously-skip-permissions",
        "--output-format", "json",
        "--model", alias,
    ]
    try:
        proc = subprocess.run(
            cmd, cwd=str(workdir), env=env, capture_output=True, text=True, timeout=420,
        )
        timeout = False
        err = None
    except subprocess.TimeoutExpired:
        proc = None
        timeout = True
        err = "timeout 420s"
    except OSError as exc:
        proc = None
        timeout = False
        err = str(exc)
    verdict = judge_landed(workdir, case)
    recent = (_stats().get("recent_requests") or [])
    last = recent[-1] if recent else {}
    only_length = (
        not verdict["ok"]
        and str((last or {}).get("finish_reason") or "") == "length"
        and str((last or {}).get("finish_class") or "") == "budget_exhausted"
    )
    if timeout or err:
        status = "fail"
        detail = err or "client error"
    elif verdict["ok"]:
        status = "pass"
        detail = verdict["detail"]
    else:
        status = "fail"
        detail = (
            "chat hit length and no file landed"
            if only_length else
            verdict["detail"]
        )
    return {
        "case_id": case["id"],
        "kind": case["kind"],
        "status": status,
        "workdir": str(workdir),
        "files": verdict["files"],
        "returncode": None if proc is None else proc.returncode,
        "only_length_no_file": only_length,
        "last_finish_class": (last or {}).get("finish_class"),
        "last_job_kind": (last or {}).get("job_kind"),
        "detail": detail,
        "tail": "" if proc is None else ((proc.stdout or "") + (proc.stderr or ""))[-400:],
    }


def level6() -> dict[str, Any]:
    """Create-file class: empty dir must land a file via Write, not chat."""
    if not _runtime_up():
        return {
            "level": "L6",
            "status": "skipped",
            "class": "create_file",
            "detail": "runtime down",
            "cases_defined": [case["id"] for case in JOB_CASES],
        }
    binary = _client_binaries().get("claude-code")
    if not binary:
        return {
            "level": "L6",
            "status": "skipped",
            "class": "create_file",
            "detail": "claude-code client_missing",
            "cases_defined": [case["id"] for case in JOB_CASES],
        }
    if not _wait_empty(timeout_s=60):
        return {"level": "L6", "status": "fail", "class": "create_file", "detail": "slot not empty"}
    full = os.environ.get("LACC_L6_FULL", "").strip() in {"1", "true", "yes"}
    planned = live_cases(full=full)
    rows = []
    for case in planned:
        if rows and not _wait_empty(timeout_s=90):
            rows.append({
                "case_id": case["id"],
                "status": "fail",
                "detail": "slot not empty before next case",
            })
            continue
        rows.append(_run_create_file_case(case, binary))
    failed = [row for row in rows if row.get("status") == "fail"]
    passed = [row for row in rows if row.get("status") == "pass"]
    status = "fail" if failed else "pass" if passed else "fail"
    return {
        "level": "L6",
        "status": status,
        "class": "create_file",
        "suite": "full" if full else "representative",
        "cases_defined": [case["id"] for case in JOB_CASES],
        "cases": rows,
        "detail": (
            f"{len(passed)}/{len(rows)} create-file cases landed"
            if not failed else
            failed[0].get("detail") or "create-file case failed"
        ),
    }


def _md(report: dict[str, Any]) -> str:
    lines = [
        "# Agent productivity evidence",
        "",
        f"Date: {time.strftime('%Y-%m-%d')}",
        f"Alias: `{report.get('alias')}`",
        f"Runtime: `{report.get('runtime_status')}`",
        "",
        "This file is the only live signature. "
        "`docs/PRODUCTION-AGENT-VALIDATION.md` and `scripts/soak_agent_serial.py` "
        "are historical / L2-adjacent and must not be used to claim production readiness.",
        "",
        "| Level | Status | Detail |",
        "|---|---|---|",
    ]
    for key in ("L0", "L1", "L2", "L3", "L4", "L5", "L6"):
        row = report["levels"].get(key) or {}
        lines.append(
            f"| {key} | {row.get('status')} | "
            f"{(row.get('detail') or row.get('note') or '')[:120]} |"
        )
    lines.extend([
        "",
        "## P0 clients",
        "",
        json.dumps(report.get("clients") or {}, indent=2, ensure_ascii=False),
        "",
        "## Verdict",
        "",
        f"- signed_through: `{report['signed_through']}`",
        f"- v0.5.1-agent eligible: `{report['v051_eligible']}`",
        f"- session-stability gate: `{report['session_stability_signed']}`",
        f"- long-run signed: `{report['long_run_signed']}`",
        f"- long-run evidence: `{report.get('long_run_evidence') or 'none'}`",
        f"- hard cancel: `{(report.get('levels') or {}).get('L5', {}).get('hard_cancel', 'not_claimed')}`",
        f"- create-file job class (L6): `{report.get('artifact_signed')}`",
        "",
        "## L5 cancel phases",
        "",
        json.dumps(((report.get("levels") or {}).get("L5") or {}).get("phases") or {}, indent=2, ensure_ascii=False),
        "",
        "Prefill/decode `slow` means the gateway accepted cancel but the slot took >10s to empty. That is not a Metal hard stop.",
        "",
    ])
    return "\n".join(lines)


def main() -> int:
    only = None
    if len(sys.argv) >= 3 and sys.argv[1] == "--only":
        only = sys.argv[2].upper()
    health = _health()
    runtime_up = _runtime_up(health)
    if only == "L5":
        row = level5() if runtime_up else {"level": "L5", "status": "skipped", "detail": "runtime down"}
        print(json.dumps(row, ensure_ascii=False, indent=2))
        return 0 if row.get("status") in {"pass", "skipped"} else 2
    if only == "L6":
        row = level6() if runtime_up else {"level": "L6", "status": "skipped", "detail": "runtime down"}
        print(json.dumps(row, ensure_ascii=False, indent=2))
        return 0 if row.get("status") in {"pass", "skipped"} else 2
    levels = {
        "L0": level0(),
        "L1": level1(),
        "L2": level2(),
        "L3": level3(),
        "L4": level4() if runtime_up else {"level": "L4", "status": "skipped", "detail": "runtime down"},
        "L5": level5() if runtime_up else {"level": "L5", "status": "skipped", "detail": "runtime down"},
        "L6": level6() if runtime_up else {"level": "L6", "status": "skipped", "detail": "runtime down"},
    }
    signed = "none"
    if levels["L1"]["status"] == "pass":
        signed = "L1"
    if levels["L0"]["status"] == "pass" and levels["L1"]["status"] == "pass":
        signed = "L1"
        for key in ("L2", "L3", "L4", "L5"):
            status = levels[key]["status"]
            if status == "pass":
                signed = key
                continue
            break
    l3_clients = (levels["L3"].get("clients") or {})
    installed_pass = any(
        isinstance(row, dict) and row.get("status") == "pass"
        for row in l3_clients.values()
    ) if isinstance(l3_clients, dict) else False
    all_missing = bool(l3_clients) and all(
        (row.get("status") == "client_missing") if isinstance(row, dict) else False
        for row in l3_clients.values()
    )
    l3_fail = any(
        isinstance(row, dict) and row.get("status") == "fail"
        for row in (l3_clients.values() if isinstance(l3_clients, dict) else [])
    )
    v051 = (
        levels["L0"]["status"] == "pass"
        and levels["L1"]["status"] == "pass"
        and levels["L2"]["status"] == "pass"
        and installed_pass
        and not l3_fail
    )
    session_stability = (
        levels["L4"]["status"] == "pass" and levels["L5"]["status"] == "pass"
    )
    # L4/L5 are deterministic short gates. Only a user-run 2h/8h soak from
    # this exact commit and alias may sign long-run readiness.
    long_run_evidence = None
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
            text=True, timeout=5, check=True,
        ).stdout.strip()
        current_runtime_fingerprint = runtime_identity().get("fingerprint")
        candidates = sorted((ROOT / "data" / "soak").glob("production-*h-*.json"), reverse=True)
        for candidate in candidates:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
            if (
                payload.get("passed") is True
                and float(payload.get("requested_hours") or 0) >= 2
                and payload.get("git_commit") == commit
                and payload.get("alias") == _alias()
                and (payload.get("runtime_identity") or {}).get("fingerprint")
                == current_runtime_fingerprint
                and int(payload.get("semantic_failures") or 0) == 0
                and int(payload.get("client_compactions") or 0) > 0
            ):
                long_run_evidence = str(candidate.relative_to(ROOT))
                break
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, json.JSONDecodeError):
        long_run_evidence = None
    long_run = long_run_evidence is not None
    report = {
        "alias": _alias(),
        "runtime_status": "running" if runtime_up else "down",
        "levels": levels,
        "clients": l3_clients,
        "signed_through": signed,
        "v051_eligible": v051,
        "session_stability_signed": session_stability,
        "long_run_signed": long_run,
        "long_run_evidence": long_run_evidence,
        "all_p0_missing": all_missing,
        "artifact_signed": levels["L6"]["status"] == "pass",
    }
    OUT.write_text(_md(report), encoding="utf-8")
    print(json.dumps({
        "ok": levels["L1"]["status"] == "pass",
        "signed_through": signed,
        "v051_eligible": v051,
        "session_stability_signed": session_stability,
        "long_run_signed": long_run,
        "long_run_evidence": long_run_evidence,
        "artifact_signed": levels["L6"]["status"] == "pass",
        "out": str(OUT),
    }, ensure_ascii=False))
    return 0 if levels["L1"]["status"] == "pass" else 2


if __name__ == "__main__":
    raise SystemExit(main())
