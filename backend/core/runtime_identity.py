"""Reproducible local Runtime identity for user-run production evidence."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from backend.core.config import load_config
from backend.core.state import read_state


def _model_manifest(path_value: Any) -> list[dict[str, Any]]:
    if not isinstance(path_value, str) or not path_value:
        return []
    path = Path(path_value)
    if not path.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for child in sorted(path.iterdir(), key=lambda item: item.name):
        if not child.is_file() or child.name.startswith("."):
            continue
        try:
            stat = child.stat()
        except OSError:
            continue
        rows.append({"name": child.name, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns})
    return rows


def runtime_identity() -> dict[str, Any]:
    """Return model/recipe/launch identity without hashing multi-GB weights."""
    state = read_state()
    cfg = load_config()
    identity = {
        "recipe": (cfg.get("recipes") or {}).get("active"),
        "mode": state.mode,
        "target_model": state.target_model,
        "draft_model": state.draft_model,
        "target_manifest": _model_manifest(state.target_path),
        "draft_manifest": _model_manifest(state.draft_path),
        "launch_config": state.launch_config if isinstance(state.launch_config, dict) else {},
    }
    raw = json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str)
    return {
        **identity,
        "fingerprint": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    }
