"""Agent catalog evidence + yard fixture contracts. No live 27B."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from backend.integrations.agents import evidence_for


YARD = Path(__file__).parent / "fixtures" / "agent_yard"


def test_tools_and_long_request_are_evidence_or_absent() -> None:
    stats = {
        "recent_requests": [
            {
                "agent": "codex",
                "request_id": "req_tool",
                "tool_count": 3,
                "estimated_input_tokens": 80,
                "total_ms": 400,
            },
            {
                "agent": "claude-code",
                "request_id": "req_long",
                "tool_count": 0,
                "estimated_input_tokens": 18000,
                "total_ms": 25000,
                "error_type": "local_queue_timeout",
            },
        ]
    }
    codex = evidence_for("codex", stats)
    assert codex["tools"] == "evidence"
    assert codex["long_request"] == "absent"
    assert codex["last_request_id"] == "req_tool"
    claude = evidence_for("claude-code", stats)
    assert claude["tools"] == "absent"
    assert claude["long_request"] == "evidence"
    assert claude["last_reject_code"] == "local_queue_timeout"
    missing = evidence_for("opencode", stats)
    assert missing["tools"] == "absent"
    assert missing["long_request"] == "absent"
    assert missing["last_request_id"] is None


def test_agent_yard_starts_red() -> None:
    """The yard must fail until an agent (or referee) patches it."""
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(YARD / "test_yard.py")],
        cwd=str(YARD),
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "failed" in (proc.stdout + proc.stderr).lower() or proc.returncode == 1


def test_agent_contracts_doc_names_four_p0() -> None:
    text = Path(__file__).resolve().parents[2].joinpath("docs/AGENT-CONTRACTS.md").read_text()
    for name in ("Claude Code", "Codex CLI", "Grok Build", "OpenCode"):
        assert name in text
    assert "soak_agent_serial.py" in text
    assert "not a chat product" in text.lower()
