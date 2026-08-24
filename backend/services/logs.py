"""Log access: categorized tail/search over the project's log files."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from backend.core.config import LOGS_DIR

LOG_FILES: dict[str, str] = {
    "runtime": "runtime.log",
    "api": "gateway.log",
    "backend": "backend.log",
    "benchmark": "benchmark.log",
}

_LEVEL_RE = re.compile(r"\b(ERROR|CRITICAL|WARN(?:ING)?|Traceback|Exception|failed|crash)", re.I)
# Do not match bare "model" — GET /v1/models health probes drowned the important view.
_IMPORTANT_RE = re.compile(
    r"\b(ERROR|CRITICAL|WARN(?:ING)?|Traceback|Exception|restart|fallback|"
    r"local_queue_full|local_queue_timeout|duplicate_inflight|"
    r"request_cancelled|deadline|runtime_unavailable)\b",
    re.I,
)
_HEALTH_NOISE_RE = re.compile(
    r"(GET\s+/v1/models\b|/v1/models\b.*\b200\b|\"GET /v1/models\")",
    re.I,
)


def is_important_line(line: str) -> bool:
    if _HEALTH_NOISE_RE.search(line) and not _LEVEL_RE.search(line):
        return False
    return bool(_IMPORTANT_RE.search(line))


def read_log(category: str, lines: int = 300, query: str = "",
             errors_only: bool = False, important_only: bool = True) -> dict[str, Any]:
    fname = LOG_FILES.get(category)
    if not fname:
        return {"ok": False, "error": f"unknown log category '{category}'"}
    path = Path(LOGS_DIR) / fname
    if not path.exists():
        return {"ok": True, "lines": [], "path": str(path), "note": "log file does not exist yet",
                "total_lines": 0, "matched_lines": 0}
    try:
        raw = path.read_text(errors="replace").splitlines()
    except OSError as e:
        return {"ok": False, "error": str(e)}

    out = raw
    if errors_only:
        out = [l for l in out if _LEVEL_RE.search(l)]
    elif important_only:
        out = [l for l in out if is_important_line(l)]
    if query:
        q = query.lower()
        out = [l for l in out if q in l.lower()]
    return {
        "ok": True,
        "lines": out[-lines:],
        "path": str(path),
        "total_lines": len(raw),
        "matched_lines": len(out),
    }


def list_categories() -> list[dict[str, Any]]:
    out = []
    for cat, fname in LOG_FILES.items():
        p = Path(LOGS_DIR) / fname
        out.append({
            "category": cat,
            "file": str(p),
            "exists": p.exists(),
            "size_bytes": p.stat().st_size if p.exists() else 0,
        })
    return out
