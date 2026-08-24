"""Durable, privacy-conscious task supervision for long-running Agents.

The inference protocols only describe one model turn.  They cannot prove that
an engineering task is complete.  This module adds an optional task ledger on
top of those protocols:

* callers opt in with ``X-LocalAI-Task-ID`` or the ``/gateway/tasks`` API;
* every turn updates a durable state machine;
* checkpoints survive gateway restarts without storing prompts/tool outputs;
* ``completed`` is only reachable after explicit acceptance verification.

The HTTP layer lives in ``backend.gateway``.  Keeping the store independent
makes the state machine testable without loading FastAPI or the MLX runtime.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from backend.core.config import DATA_DIR, PROJECT_ROOT, load_config

TASK_LEDGER_PATH = DATA_DIR / "task_ledger.json"
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
CHECKPOINT_KINDS = {
    "progress", "artifact", "tool", "test", "git", "compaction", "handoff",
}
TERMINAL_STATES = {"completed", "cancelled"}
MAX_CHECKPOINTS = 64


class TaskSupervisorError(ValueError):
    """A task contract is invalid or cannot make the requested transition."""


def _now() -> float:
    return time.time()


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]


def _task_id(value: Any) -> str:
    text = str(value or "").strip()
    if not TASK_ID_RE.fullmatch(text):
        raise TaskSupervisorError(
            "task_id must be 1-128 characters using letters, numbers, '.', '_', ':', or '-'."
        )
    return text


def _allowed_roots() -> list[Path]:
    cfg = load_config()
    raw = (cfg.get("agent_runtime") or {}).get("task_workspace_roots") or []
    roots = [PROJECT_ROOT.resolve()]
    if isinstance(raw, list):
        for value in raw:
            try:
                roots.append(Path(os.path.expanduser(str(value))).resolve())
            except (OSError, RuntimeError):
                continue
    return roots


def _workspace_root(value: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        candidate = Path(os.path.expanduser(str(value))).resolve()
    except (OSError, RuntimeError) as exc:
        raise TaskSupervisorError(f"invalid workspace_root: {exc}") from exc
    if not any(candidate == root or root in candidate.parents for root in _allowed_roots()):
        raise TaskSupervisorError(
            "workspace_root is outside agent_runtime.task_workspace_roots. "
            "Add the directory explicitly before enabling file verification."
        )
    return str(candidate)


def _criterion(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise TaskSupervisorError("acceptance criteria must be objects")
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in {"file_exists", "file_min_bytes", "sha256", "external"}:
        raise TaskSupervisorError(
            "criterion kind must be file_exists, file_min_bytes, sha256, or external"
        )
    criterion_id = str(raw.get("id") or f"criterion_{index + 1}").strip()
    if not TASK_ID_RE.fullmatch(criterion_id):
        raise TaskSupervisorError("criterion id has an invalid format")
    result: dict[str, Any] = {"id": criterion_id, "kind": kind}
    if kind != "external":
        relative = str(raw.get("path") or "").strip()
        path = Path(relative)
        if not relative or path.is_absolute() or ".." in path.parts:
            raise TaskSupervisorError("file criterion paths must be relative and cannot contain '..'")
        result["path"] = relative
    if kind == "file_min_bytes":
        try:
            result["min_bytes"] = max(1, int(raw.get("min_bytes") or 1))
        except (TypeError, ValueError) as exc:
            raise TaskSupervisorError("min_bytes must be an integer") from exc
    if kind == "sha256":
        expected = str(raw.get("sha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise TaskSupervisorError("sha256 criteria require a 64-character hex digest")
        result["sha256"] = expected
    if kind == "external":
        # A label is metadata, never evidence or a hidden prompt.
        label = str(raw.get("label") or criterion_id).strip()[:160]
        result["label"] = label
    return result


class TaskSupervisor:
    def __init__(self, path: Path = TASK_LEDGER_PATH) -> None:
        self.path = path
        self._lock = threading.RLock()

    def _read(self) -> dict[str, Any]:
        try:
            with open(self.path, encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            payload = {}
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            raise TaskSupervisorError(
                "task ledger is unreadable; refusing to overwrite durable state"
            ) from exc
        tasks = payload.get("tasks") if isinstance(payload, dict) else None
        return {"version": 1, "tasks": tasks if isinstance(tasks, dict) else {}}

    @staticmethod
    def _limits() -> tuple[int, float]:
        policy = load_config().get("agent_runtime") or {}
        try:
            max_entries = max(1, int(policy.get("task_state_max_entries") or 512))
        except (TypeError, ValueError):
            max_entries = 512
        try:
            terminal_ttl_s = max(3600.0, float(
                policy.get("task_terminal_ttl_s") or 30 * 86400
            ))
        except (TypeError, ValueError):
            terminal_ttl_s = 30 * 86400.0
        return max_entries, terminal_ttl_s

    def _prune(self, payload: dict[str, Any]) -> None:
        tasks = payload["tasks"]
        max_entries, terminal_ttl_s = self._limits()
        cutoff = _now() - terminal_ttl_s
        expired = [
            task_id for task_id, task in tasks.items()
            if isinstance(task, dict)
            and task.get("state") in TERMINAL_STATES
            and float(task.get("completed_at") or task.get("updated_at") or 0) < cutoff
        ]
        for task_id in expired:
            tasks.pop(task_id, None)
        if len(tasks) <= max_entries:
            return
        terminal = sorted(
            (
                (task_id, task) for task_id, task in tasks.items()
                if isinstance(task, dict) and task.get("state") in TERMINAL_STATES
            ),
            key=lambda row: float(row[1].get("updated_at") or 0),
        )
        for task_id, _task in terminal:
            if len(tasks) <= max_entries:
                break
            tasks.pop(task_id, None)

    def _write(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)

    def create(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            payload = self._read()
            self._prune(payload)
            requested_id = body.get("task_id")
            task_id = _task_id(requested_id or f"task_{uuid.uuid4().hex[:16]}")
            if task_id in payload["tasks"]:
                existing = payload["tasks"][task_id]
                # Creation is idempotent only when the contract is identical.
                proposed = {
                    "workspace_root": _workspace_root(body.get("workspace_root")),
                    "criteria": [
                        _criterion(row, i)
                        for i, row in enumerate(body.get("acceptance_criteria") or [])
                    ],
                }
                current = {
                    "workspace_root": existing.get("workspace_root"),
                    "criteria": existing.get("acceptance_criteria") or [],
                }
                if proposed != current:
                    raise TaskSupervisorError("task_id already exists with a different contract")
                return existing
            max_entries, _terminal_ttl_s = self._limits()
            if len(payload["tasks"]) >= max_entries:
                terminal = sorted(
                    (
                        (existing_id, task) for existing_id, task in payload["tasks"].items()
                        if isinstance(task, dict) and task.get("state") in TERMINAL_STATES
                    ),
                    key=lambda row: float(row[1].get("updated_at") or 0),
                )
                if terminal:
                    payload["tasks"].pop(terminal[0][0], None)
                if len(payload["tasks"]) >= max_entries:
                    raise TaskSupervisorError(
                        "task ledger is full of active tasks; complete or cancel one before creating another"
                    )
            criteria_raw = body.get("acceptance_criteria") or []
            if not isinstance(criteria_raw, list):
                raise TaskSupervisorError("acceptance_criteria must be a list")
            criteria = [_criterion(row, i) for i, row in enumerate(criteria_raw)]
            root = _workspace_root(body.get("workspace_root"))
            if any(row["kind"] != "external" for row in criteria) and not root:
                raise TaskSupervisorError("workspace_root is required for file acceptance criteria")
            now = _now()
            task = {
                "task_id": task_id,
                "state": "active",
                "revision": 1,
                "created_at": now,
                "updated_at": now,
                "workspace_root": root,
                "acceptance_criteria": criteria,
                "verification": {},
                "checkpoints": [],
                "turn_count": 0,
                "resume_count": 0,
                "last_request_id": None,
                "last_turn_outcome": None,
                "continuation_required": False,
                "completion_verified": False,
            }
            payload["tasks"][task_id] = task
            self._write(payload)
            return task

    def get_or_create(self, task_id: str) -> dict[str, Any]:
        task_id = _task_id(task_id)
        with self._lock:
            payload = self._read()
            existing = payload["tasks"].get(task_id)
            if isinstance(existing, dict):
                return existing
        return self.create({"task_id": task_id})

    def get(self, task_id: str) -> dict[str, Any] | None:
        task_id = _task_id(task_id)
        with self._lock:
            task = self._read()["tasks"].get(task_id)
            return task if isinstance(task, dict) else None

    def set_contract(self, task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        criteria_raw = body.get("acceptance_criteria") or []
        if not isinstance(criteria_raw, list):
            raise TaskSupervisorError("acceptance_criteria must be a list")
        criteria = [_criterion(row, i) for i, row in enumerate(criteria_raw)]
        if not criteria:
            raise TaskSupervisorError("at least one acceptance criterion is required")
        root = _workspace_root(body.get("workspace_root"))
        if any(row["kind"] != "external" for row in criteria) and not root:
            raise TaskSupervisorError("workspace_root is required for file acceptance criteria")

        def update(task: dict[str, Any]) -> None:
            if task.get("state") in TERMINAL_STATES:
                raise TaskSupervisorError(f"task is already {task.get('state')}")
            task["workspace_root"] = root
            task["acceptance_criteria"] = criteria
            task["verification"] = {}
            task["completion_verified"] = False
            if task.get("state") in {"ready_to_complete", "verifying"}:
                task["state"] = "active"

        return self._mutate(task_id, update)

    def list(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            tasks = [row for row in self._read()["tasks"].values() if isinstance(row, dict)]
        tasks.sort(key=lambda row: float(row.get("updated_at") or 0), reverse=True)
        return tasks[:max(1, min(int(limit), 200))]

    def _mutate(self, task_id: str, fn: Any) -> dict[str, Any]:
        task_id = _task_id(task_id)
        with self._lock:
            payload = self._read()
            task = payload["tasks"].get(task_id)
            if not isinstance(task, dict):
                raise TaskSupervisorError("task not found")
            fn(task)
            task["revision"] = int(task.get("revision") or 0) + 1
            task["updated_at"] = _now()
            payload["tasks"][task_id] = task
            self._write(payload)
            return task

    def attach_request(self, task_id: str, trace: dict[str, Any]) -> dict[str, Any]:
        self.get_or_create(task_id)

        def update(task: dict[str, Any]) -> None:
            if task.get("state") in TERMINAL_STATES:
                raise TaskSupervisorError(f"task is already {task.get('state')}")
            task["state"] = "running"
            task["last_request_id"] = trace.get("request_id")
            task["last_agent"] = trace.get("agent")
            task["last_dialect"] = trace.get("dialect")
            task["turn_count"] = int(task.get("turn_count") or 0) + 1
            task["continuation_required"] = False

        return self._mutate(task_id, update)

    def finish_turn(self, task_id: str, trace: dict[str, Any]) -> dict[str, Any]:
        outcome = str(trace.get("turn_outcome") or "completed_unknown")
        state_by_outcome = {
            "tool_required": "waiting_tool",
            "incomplete": "waiting_continuation",
            "cancelled": "interrupted",
            "rejected": "interrupted",
            "error": "interrupted",
            "final_candidate": "verifying",
            "completed_unknown": "active",
        }

        def update(task: dict[str, Any]) -> None:
            if task.get("state") == "completed":
                return
            task["state"] = state_by_outcome.get(outcome, "active")
            task["last_request_id"] = trace.get("request_id")
            task["last_turn_outcome"] = outcome
            task["continuation_required"] = bool(trace.get("continuation_required"))
            task["last_context_pressure"] = trace.get("context_pressure")
            task["last_input_tokens"] = trace.get("input_tokens")

        return self._mutate(task_id, update)

    def checkpoint(self, task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        kind = str(body.get("kind") or "progress").strip().lower()
        if kind not in CHECKPOINT_KINDS:
            raise TaskSupervisorError(f"checkpoint kind must be one of {sorted(CHECKPOINT_KINDS)}")
        status = str(body.get("status") or "passed").strip().lower()
        if status not in {"passed", "failed", "partial"}:
            raise TaskSupervisorError("checkpoint status must be passed, failed, or partial")
        artifact_paths = body.get("artifact_paths") or []
        if not isinstance(artifact_paths, list) or len(artifact_paths) > 32:
            raise TaskSupervisorError("artifact_paths must be a list with at most 32 entries")
        clean_paths: list[str] = []
        for value in artifact_paths:
            path = str(value).strip()
            if not path or len(path) > 512:
                raise TaskSupervisorError("artifact path is empty or too long")
            clean_paths.append(path)
        evidence = body.get("evidence")
        checkpoint = {
            "checkpoint_id": f"cp_{uuid.uuid4().hex[:12]}",
            "kind": kind,
            "status": status,
            "created_at": _now(),
            "artifact_paths": clean_paths,
            # Store only a digest. Tool output and test logs remain in the repo
            # or Agent client, never in the gateway ledger.
            "evidence_digest": _digest(evidence) if evidence not in (None, "") else None,
        }

        def update(task: dict[str, Any]) -> None:
            if task.get("state") in TERMINAL_STATES:
                raise TaskSupervisorError(f"task is already {task.get('state')}")
            rows = list(task.get("checkpoints") or [])
            rows.append(checkpoint)
            task["checkpoints"] = rows[-MAX_CHECKPOINTS:]
            task["last_checkpoint_id"] = checkpoint["checkpoint_id"]
            if kind == "compaction" and status == "passed":
                task["compaction_count"] = int(task.get("compaction_count") or 0) + 1
            if kind in {"artifact", "test", "git"} and status == "passed":
                task["state"] = "active"

        return self._mutate(task_id, update)

    def resume(self, task_id: str) -> dict[str, Any]:
        def update(task: dict[str, Any]) -> None:
            if task.get("state") == "completed":
                raise TaskSupervisorError("completed tasks cannot be resumed")
            task["state"] = "active"
            task["resume_count"] = int(task.get("resume_count") or 0) + 1
            task["continuation_required"] = False

        return self._mutate(task_id, update)

    def cancel(self, task_id: str) -> dict[str, Any]:
        def update(task: dict[str, Any]) -> None:
            if task.get("state") == "completed":
                raise TaskSupervisorError("completed tasks cannot be cancelled")
            task["state"] = "cancelled"
            task["cancelled_at"] = _now()
            task["continuation_required"] = False

        return self._mutate(task_id, update)

    def verify(self, task_id: str, reports: Any = None) -> dict[str, Any]:
        reports_by_id: dict[str, dict[str, Any]] = {}
        if reports not in (None, []):
            if not isinstance(reports, list):
                raise TaskSupervisorError("reports must be a list")
            for raw in reports:
                if not isinstance(raw, dict):
                    raise TaskSupervisorError("verification reports must be objects")
                cid = str(raw.get("criterion_id") or "")
                reports_by_id[cid] = raw

        def update(task: dict[str, Any]) -> None:
            root = Path(str(task["workspace_root"])) if task.get("workspace_root") else None
            results: dict[str, Any] = {}
            for criterion in task.get("acceptance_criteria") or []:
                cid = criterion["id"]
                kind = criterion["kind"]
                ok = False
                detail = "not verified"
                if kind == "external":
                    report = reports_by_id.get(cid) or {}
                    previous = (task.get("verification") or {}).get(cid) or {}
                    if report:
                        ok = report.get("status") == "passed"
                        evidence = report.get("evidence")
                        results[cid] = {
                            "ok": ok,
                            "detail": (
                                "external referee passed" if ok
                                else "external referee has not passed"
                            ),
                            "source": "external",
                            "evidence_digest": (
                                _digest(evidence) if evidence not in (None, "") else None
                            ),
                        }
                    elif previous.get("source") == "external":
                        results[cid] = previous
                    else:
                        results[cid] = {
                            "ok": False,
                            "detail": "external referee has not passed",
                            "source": "external",
                            "evidence_digest": None,
                        }
                    continue
                assert root is not None
                path = (root / criterion["path"]).resolve()
                if not (path == root or root in path.parents):
                    detail = "resolved path escaped workspace"
                elif kind == "file_exists":
                    ok = path.is_file()
                    detail = "file exists" if ok else "file is missing"
                elif kind == "file_min_bytes":
                    size = path.stat().st_size if path.is_file() else 0
                    ok = size >= int(criterion["min_bytes"])
                    detail = f"size={size} required={criterion['min_bytes']}"
                elif kind == "sha256":
                    if path.is_file():
                        hasher = hashlib.sha256()
                        with open(path, "rb") as handle:
                            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                                hasher.update(chunk)
                        digest = hasher.hexdigest()
                        ok = digest == criterion["sha256"]
                        detail = f"sha256={digest}"
                    else:
                        detail = "file is missing"
                results[cid] = {"ok": ok, "detail": detail, "source": "gateway"}
            task["verification"] = results
            task["completion_verified"] = bool(task.get("acceptance_criteria")) and all(
                row.get("ok") for row in results.values()
            ) and len(results) == len(task.get("acceptance_criteria") or [])
            task["state"] = "ready_to_complete" if task["completion_verified"] else "verifying"

        return self._mutate(task_id, update)

    def complete(self, task_id: str, reports: Any = None) -> dict[str, Any]:
        task = self.verify(task_id, reports)
        if not task.get("completion_verified"):
            raise TaskSupervisorError("acceptance criteria have not all passed")

        def update(row: dict[str, Any]) -> None:
            row["state"] = "completed"
            row["completed_at"] = _now()
            row["continuation_required"] = False

        return self._mutate(task_id, update)
