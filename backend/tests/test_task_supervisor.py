from __future__ import annotations

import json
from pathlib import Path

import pytest

import backend.task_supervisor as task_mod
from backend.task_supervisor import TaskSupervisor, TaskSupervisorError


@pytest.fixture
def supervisor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TaskSupervisor:
    monkeypatch.setattr(task_mod, "_allowed_roots", lambda: [tmp_path.resolve()])
    return TaskSupervisor(tmp_path / "ledger.json")


def test_file_contract_requires_referee_before_completion(
    supervisor: TaskSupervisor, tmp_path: Path,
) -> None:
    task = supervisor.create({
        "task_id": "task_delivery",
        "workspace_root": str(tmp_path),
        "acceptance_criteria": [
            {"id": "artifact", "kind": "file_min_bytes", "path": "out.txt", "min_bytes": 4},
        ],
    })
    assert task["state"] == "active"

    trace = {"request_id": "req_1", "agent": "codex", "dialect": "responses"}
    task = supervisor.attach_request("task_delivery", trace)
    assert task["state"] == "running"
    task = supervisor.finish_turn("task_delivery", {
        **trace, "turn_outcome": "final_candidate", "continuation_required": False,
    })
    assert task["state"] == "verifying"
    assert task["completion_verified"] is False
    with pytest.raises(TaskSupervisorError, match="not all passed"):
        supervisor.complete("task_delivery")

    (tmp_path / "out.txt").write_text("landed", encoding="utf-8")
    task = supervisor.verify("task_delivery")
    assert task["state"] == "ready_to_complete"
    task = supervisor.complete("task_delivery")
    assert task["state"] == "completed"
    assert task["completion_verified"] is True


def test_interrupted_task_resumes_from_digest_only_checkpoint(
    supervisor: TaskSupervisor, tmp_path: Path,
) -> None:
    supervisor.create({"task_id": "task_resume"})
    supervisor.attach_request("task_resume", {
        "request_id": "req_2", "agent": "claude-code", "dialect": "anthropic_messages",
    })
    task = supervisor.finish_turn("task_resume", {
        "request_id": "req_2", "turn_outcome": "incomplete",
        "continuation_required": True, "input_tokens": 50000,
    })
    assert task["state"] == "waiting_continuation"
    task = supervisor.checkpoint("task_resume", {
        "kind": "compaction", "status": "passed",
        "artifact_paths": ["docs/HANDOVER.md"],
        "evidence": "private tool output must not be stored",
    })
    checkpoint = task["checkpoints"][-1]
    assert checkpoint["evidence_digest"]
    ledger_text = (tmp_path / "ledger.json").read_text(encoding="utf-8")
    assert "private tool output" not in ledger_text
    task = supervisor.resume("task_resume")
    assert task["state"] == "active"
    assert task["resume_count"] == 1
    assert task["compaction_count"] == 1


def test_auto_created_task_can_receive_contract_later(
    supervisor: TaskSupervisor, tmp_path: Path,
) -> None:
    supervisor.get_or_create("task_adopted")
    (tmp_path / "result.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    task = supervisor.set_contract("task_adopted", {
        "workspace_root": str(tmp_path),
        "acceptance_criteria": [
            {"kind": "file_exists", "path": "result.json"},
            {"id": "tests", "kind": "external", "label": "pytest"},
        ],
    })
    assert len(task["acceptance_criteria"]) == 2
    task = supervisor.verify("task_adopted", [
        {"criterion_id": "tests", "status": "passed", "evidence": "12 passed"},
    ])
    assert task["completion_verified"] is True
    # A second verify/complete may reuse the persisted external referee result.
    task = supervisor.complete("task_adopted")
    assert task["state"] == "completed"


def test_workspace_and_relative_path_boundaries(
    supervisor: TaskSupervisor, tmp_path: Path,
) -> None:
    with pytest.raises(TaskSupervisorError, match="outside"):
        supervisor.create({
            "task_id": "task_escape_root",
            "workspace_root": str(tmp_path.parent),
            "acceptance_criteria": [{"kind": "file_exists", "path": "x"}],
        })
    with pytest.raises(TaskSupervisorError, match="relative"):
        supervisor.create({
            "task_id": "task_escape_path",
            "workspace_root": str(tmp_path),
            "acceptance_criteria": [{"kind": "file_exists", "path": "../secret"}],
        })


def test_corrupt_ledger_is_never_silently_overwritten(
    supervisor: TaskSupervisor, tmp_path: Path,
) -> None:
    (tmp_path / "ledger.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(TaskSupervisorError, match="refusing to overwrite"):
        supervisor.create({"task_id": "task_after_corruption"})
    assert (tmp_path / "ledger.json").read_text(encoding="utf-8") == "{broken"


def test_capacity_never_evicts_active_tasks(
    supervisor: TaskSupervisor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(supervisor, "_limits", lambda: (2, 30 * 86400.0))
    supervisor.create({"task_id": "task_capacity_a"})
    supervisor.create({"task_id": "task_capacity_b"})
    with pytest.raises(TaskSupervisorError, match="full of active"):
        supervisor.create({"task_id": "task_capacity_c"})
    supervisor.cancel("task_capacity_a")
    task = supervisor.create({"task_id": "task_capacity_c"})
    assert task["state"] == "active"
    assert supervisor.get("task_capacity_a") is None
