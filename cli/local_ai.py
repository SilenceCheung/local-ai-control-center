#!/usr/bin/env python3
"""local-ai — CLI for Local AI Control Center.

Talks to the same control backend as the web dashboard. If the backend is not
running, start/stop fall back to direct process management.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKEND = "http://127.0.0.1:8787"
GATEWAY = "http://127.0.0.1:8080"
VENV_PY = PROJECT_ROOT / ".venv" / "bin" / "python"


def _req(method: str, path: str, body: dict | None = None, timeout: int = 330):
    url = BACKEND + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _gateway_req(method: str, path: str, body: dict | None = None, timeout: int = 30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        GATEWAY + path, data=data, method=method,
        headers={"content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"gateway HTTP {exc.code}: {payload}") from exc


def _json_file(path: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return payload


def _backend_up() -> bool:
    try:
        _req("GET", "/api/health", timeout=3)
        return True
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _start_backend_processes() -> None:
    logs = PROJECT_ROOT / "logs"
    logs.mkdir(exist_ok=True)
    for module, port in (("backend.main:app", 8787), ("backend.gateway:app", 8080)):
        check = subprocess.run(["lsof", f"-tiTCP:{port}", "-sTCP:LISTEN"], capture_output=True)
        if check.stdout.strip():
            continue
        logf = open(logs / ("backend.log" if port == 8787 else "gateway.log"), "a")
        subprocess.Popen(
            [str(VENV_PY), "-m", "uvicorn", module, "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(PROJECT_ROOT), stdout=logf, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    for _ in range(30):
        if _backend_up():
            return
        time.sleep(0.5)
    print("warning: backend did not respond within 15 s — check logs/backend.log", file=sys.stderr)


def cmd_start() -> int:
    if not _backend_up():
        print("starting control backend + gateway…")
        _start_backend_processes()
    print("starting runtime (model load may take up to a few minutes)…")
    d = _req("POST", "/api/runtime/start")
    print(f"runtime: {d['status']} · mode={d['mode']} · engine={d.get('engine')} · healthy={d['http_healthy']}")
    return 0 if d["status"] == "running" else 1


def cmd_stop() -> int:
    d = _req("POST", "/api/runtime/stop")
    print(f"runtime: {d['status']}")
    return 0


def cmd_restart() -> int:
    d = _req("POST", "/api/runtime/restart")
    print(f"runtime: {d['status']} · mode={d['mode']} · healthy={d['http_healthy']}")
    return 0 if d["status"] == "running" else 1


def _listen_pid(port: int) -> int | None:
    check = subprocess.run(
        ["lsof", f"-tiTCP:{port}", "-sTCP:LISTEN"],
        capture_output=True, text=True,
    )
    for line in (check.stdout or "").split():
        try:
            return int(line)
        except ValueError:
            continue
    return None


def _launchd_gateway_loaded() -> bool:
    uid = os.getuid()
    label = "com.localai.controlcenter.gateway"
    listed = subprocess.run(
        ["launchctl", "list", label],
        capture_output=True, text=True,
    )
    if listed.returncode == 0:
        return True
    printed = subprocess.run(
        ["launchctl", "print", f"gui/{uid}/{label}"],
        capture_output=True, text=True,
    )
    return printed.returncode == 0


def _gateway_health(timeout: float = 2.0) -> dict:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=timeout) as r:
            return json.loads(r.read())
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return {}


def _wait_listen(port: int, timeout_s: float = 20.0) -> int | None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        pid = _listen_pid(port)
        if pid is not None:
            return pid
        time.sleep(0.2)
    return None


def _start_gateway_process() -> None:
    logs = PROJECT_ROOT / "logs"
    logs.mkdir(exist_ok=True)
    logf = open(logs / "gateway.log", "a")
    subprocess.Popen(
        [str(VENV_PY), "-m", "uvicorn", "backend.gateway:app",
         "--host", "127.0.0.1", "--port", "8080"],
        cwd=str(PROJECT_ROOT), stdout=logf, stderr=subprocess.STDOUT,
        start_new_session=True,
    )


def cmd_restart_gateway() -> int:
    """Restart 8080 only. Never signals 18080 / the loaded 27B process."""
    runtime_before = _listen_pid(18080)
    if runtime_before is None:
        print("error: runtime 18080 is not listening — refusing to touch 8080", file=sys.stderr)
        return 2
    old_gateway = _listen_pid(8080)
    print(f"runtime 18080 : pid {runtime_before} (must survive)")
    print(f"gateway 8080  : pid {old_gateway or 'not listening'}")
    if _launchd_gateway_loaded():
        uid = os.getuid()
        label = f"gui/{uid}/com.localai.controlcenter.gateway"
        print("restarting launchd gateway job…")
        kicked = subprocess.run(["launchctl", "kickstart", "-k", label], capture_output=True)
        if kicked.returncode != 0:
            print("kickstart failed; killing 8080 listener only", file=sys.stderr)
            if old_gateway:
                subprocess.run(["kill", str(old_gateway)], check=False)
    else:
        if old_gateway:
            subprocess.run(["kill", str(old_gateway)], check=False)
        freed = time.time() + 8
        while time.time() < freed and _listen_pid(8080) == old_gateway:
            time.sleep(0.15)
        if _listen_pid(8080) is None:
            print("starting detached uvicorn on 8080…")
            _start_gateway_process()
    new_gateway = _wait_listen(8080, 20)
    if new_gateway is None:
        print("error: 8080 did not come back", file=sys.stderr)
        return 1
    runtime_after = _listen_pid(18080)
    if runtime_after != runtime_before:
        print(
            f"error: 18080 pid changed {runtime_before} → {runtime_after} "
            "(Stop 27B was not requested)",
            file=sys.stderr,
        )
        return 3
    health = {}
    deadline = time.time() + 10
    while time.time() < deadline:
        health = _gateway_health()
        if health.get("gateway") == "ok":
            break
        time.sleep(0.25)
    runtime = health.get("runtime") if isinstance(health.get("runtime"), dict) else {}
    loaded = bool(runtime.get("model_loaded"))
    print(f"gateway 8080  : pid {new_gateway} · health={health.get('gateway')}")
    print(f"runtime 18080 : pid {runtime_after} · model_loaded={loaded}")
    if health.get("gateway") != "ok" or not loaded:
        print("error: gateway came back but runtime is not loaded", file=sys.stderr)
        return 4
    return 0


def cmd_status() -> int:
    if not _backend_up():
        print("control backend : not running (http://127.0.0.1:8787)")
        return 1
    h = _req("GET", "/api/health", timeout=10)
    rt = h["runtime"]
    print(f"control backend : ok (http://127.0.0.1:8787)")
    print(f"api gateway     : {'ok' if h['api']['ok'] else 'DOWN'} (http://127.0.0.1:{h['ports']['api']}/v1)")
    print(f"runtime         : {rt['status']} · mode={rt['mode']} · model_loaded={rt['model_loaded']} · draft_loaded={rt['draft_loaded']}")
    if rt.get("error"):
        print(f"error           : {rt['error']}")
    return 0


def cmd_benchmark() -> int:
    print("running quick benchmark (coding_long)…")
    r = _req("POST", "/api/benchmark/quick", {"prompt_key": "coding_long"})
    if not r.get("ok"):
        print(f"could not start: {r.get('error')}")
        return 1
    while True:
        time.sleep(3)
        j = _req("GET", "/api/benchmark/job", timeout=10)
        if not j["busy"]:
            res = (j["job"] or {}).get("result") or {}
            if res.get("ok"):
                print(f"tokens={res['tokens']} tok/s={res['tok_s']} ttft={res['ttft_s']}s "
                      f"acceptance={res.get('acceptance_rate')}")
                return 0
            print(f"benchmark failed: {res.get('error') or (j['job'] or {}).get('error')}")
            return 1
        sys.stdout.write(".")
        sys.stdout.flush()


def cmd_logs() -> int:
    d = _req("GET", "/api/logs?category=runtime&lines=60&important_only=true", timeout=10)
    print("\n".join(d.get("lines", [])))
    return 0


def cmd_open() -> int:
    subprocess.run(["open", "http://127.0.0.1:8787"])
    return 0


def cmd_app() -> int:
    app = PROJECT_ROOT / "dist" / "Local AI.app"
    if not app.exists():
        print("error: Local AI.app is not built yet\n"
              "       run: bash scripts/build_app.sh", file=sys.stderr)
        return 1
    subprocess.run(["open", str(app)])
    return 0


def cmd_task(argv: list[str]) -> int:
    """Durable task control without teaching the gateway to execute shell."""
    usage = (
        "usage:\n"
        "  local-ai task create MANIFEST.json\n"
        "  local-ai task list\n"
        "  local-ai task status TASK_ID\n"
        "  local-ai task checkpoint TASK_ID CHECKPOINT.json\n"
        "  local-ai task resume TASK_ID\n"
        "  local-ai task cancel TASK_ID\n"
        "  local-ai task verify TASK_ID [REPORTS.json]\n"
        "  local-ai task complete TASK_ID [REPORTS.json]"
    )
    if not argv:
        print(usage, file=sys.stderr)
        return 2
    action = argv[0]
    if action == "create" and len(argv) == 2:
        result = _gateway_req("POST", "/gateway/tasks", _json_file(argv[1]))
    elif action == "list" and len(argv) == 1:
        result = _gateway_req("GET", "/gateway/tasks")
    elif action == "status" and len(argv) == 2:
        result = _gateway_req("GET", f"/gateway/tasks/{argv[1]}")
    elif action == "checkpoint" and len(argv) == 3:
        result = _gateway_req(
            "POST", f"/gateway/tasks/{argv[1]}/checkpoints", _json_file(argv[2]),
        )
    elif action == "resume" and len(argv) == 2:
        result = _gateway_req("POST", f"/gateway/tasks/{argv[1]}/resume")
    elif action == "cancel" and len(argv) == 2:
        result = _gateway_req("POST", f"/gateway/tasks/{argv[1]}/cancel")
    elif action in {"verify", "complete"} and len(argv) in {2, 3}:
        body = _json_file(argv[2]) if len(argv) == 3 else {}
        result = _gateway_req("POST", f"/gateway/tasks/{argv[1]}/{action}", body)
    else:
        print(usage, file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    cmds = {
        "start": cmd_start, "stop": cmd_stop, "restart": cmd_restart,
        "restart-gateway": cmd_restart_gateway,
        "status": cmd_status, "benchmark": cmd_benchmark,
        "logs": cmd_logs, "open": cmd_open, "app": cmd_app,
    }
    if len(sys.argv) >= 2 and sys.argv[1] == "task":
        try:
            return cmd_task(sys.argv[2:])
        except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        print("usage: local-ai {start|stop|restart|restart-gateway|status|benchmark|logs|open|app|task}")
        return 2
    try:
        return cmds[sys.argv[1]]()
    except urllib.error.URLError:
        print("error: control backend is not reachable at http://127.0.0.1:8787\n"
              "       run 'local-ai start' or check logs/backend.log", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
