"""Context-window truth and pre-admission for local Agent requests.

The public limit is the smallest limit proven by configuration and the local
tokenizer.  Requests are counted with the target tokenizer/chat template when
available; a conservative JSON estimate is used only when tokenizer loading
fails.  History is never silently truncated because that can corrupt tool
loops.
"""

from __future__ import annotations

import copy
import json
import math
import shlex
import subprocess
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any

from backend.core.config import load_config
from backend.core.state import pid_alive, read_state
from backend.models.registry import resolve_path


class ContextWindowExceeded(ValueError):
    def __init__(self, details: dict[str, Any]) -> None:
        self.details = details
        super().__init__(
            "Request needs "
            f"{details['required_tokens']} tokens but the active model/runtime "
            f"allows {details['effective_context_tokens']}. Reduce conversation "
            "history, tool schemas, or max output tokens."
        )


_tokenizer_lock = threading.Lock()


def _finite_positive(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number <= 0 or number >= 1_000_000_000:
        return None
    return number


@lru_cache(maxsize=4)
def _load_local_tokenizer(model_path: str):  # type: ignore[no-untyped-def]
    from mlx_lm.tokenizer_utils import load

    with _tokenizer_lock:
        return load(Path(model_path))


def _target_path(cfg: dict[str, Any]) -> str | None:
    model = (cfg.get("runtime") or {}).get("target_model")
    if not isinstance(model, str) or not model:
        return None
    resolved = resolve_path(model)
    if resolved and Path(resolved).is_dir():
        return resolved
    candidate = Path(model).expanduser()
    return str(candidate.resolve()) if candidate.is_dir() else None


def _model_limit_from_config(model_path: str | None) -> int | None:
    if not model_path:
        return None
    try:
        with open(Path(model_path) / "config.json", encoding="utf-8") as f:
            blob = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    for key in ("max_position_embeddings", "max_sequence_length", "seq_length"):
        if limit := _finite_positive(blob.get(key)):
            return limit
    return None


def _running_engine_limit() -> int | None:
    """Read the effective launch value so pending Settings do not leak early."""
    state = read_state()
    if state.status != "running" or not pid_alive(state.pid):
        return None
    launch = state.launch_config if isinstance(state.launch_config, dict) else {}
    if limit := _finite_positive(launch.get("max_context")):
        return limit
    if state.mode != "fast" or not state.pid:
        return None
    try:
        result = subprocess.run(
            ["ps", "-ww", "-p", str(state.pid), "-o", "command="],
            capture_output=True, text=True, timeout=2, check=False,
        )
        command = shlex.split((result.stdout or "").strip())
        index = command.index("--dflash-max-ctx")
        return _finite_positive(command[index + 1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def context_capabilities(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    blob = cfg if isinstance(cfg, dict) else load_config()
    runtime = blob.get("runtime") or {}
    configured_limit = _finite_positive(runtime.get("max_context")) or 65_536
    running_limit = _running_engine_limit()
    engine_limit = running_limit or configured_limit
    model_path = _target_path(blob)
    model_limit = _model_limit_from_config(model_path)
    tokenizer_limit = None
    tokenizer_available = False
    if model_path:
        try:
            tokenizer = _load_local_tokenizer(model_path)
            tokenizer_available = True
            tokenizer_limit = _finite_positive(getattr(tokenizer, "model_max_length", None))
        except Exception:
            tokenizer_available = False
    proven = [engine_limit]
    if model_limit:
        proven.append(model_limit)
    if tokenizer_limit:
        proven.append(tokenizer_limit)
    effective = min(proven)
    agent_runtime = blob.get("agent_runtime") or {}
    recommended = _finite_positive(agent_runtime.get("recommended_context_tokens")) or 65_536
    recommended = min(effective, recommended)

    def policy_pct(key: str, default: int) -> int:
        try:
            return max(1, min(100, int(agent_runtime.get(key) or default)))
        except (TypeError, ValueError):
            return default

    compact_pct = policy_pct("compaction_trigger_pct", 75)
    warning_pct = policy_pct("context_warning_pct", 70)
    critical_pct = max(warning_pct, policy_pct("context_critical_pct", 90))
    return {
        "effective_context_tokens": effective,
        "engine_context_tokens": engine_limit,
        "configured_context_tokens": configured_limit,
        "running_context_tokens": running_limit,
        "restart_required_for_context": bool(
            running_limit is not None and running_limit != configured_limit
        ),
        "model_context_tokens": model_limit or tokenizer_limit,
        "tokenizer_context_tokens": tokenizer_limit,
        "tokenizer_available": tokenizer_available,
        "target_model": runtime.get("target_model"),
        "target_path": model_path,
        "reserve_tokens": max(0, int(runtime.get("context_reserve_tokens") or 512)),
        "recommended_context_tokens": recommended,
        "compaction_trigger_tokens": max(1, recommended * compact_pct // 100),
        "context_warning_tokens": max(1, recommended * warning_pct // 100),
        "context_critical_tokens": max(1, recommended * critical_pct // 100),
        "compaction_trigger_pct": compact_pct,
        "context_warning_pct": warning_pct,
        "context_critical_pct": critical_pct,
        "policy": "min(engine, model, tokenizer)",
    }


def _fallback_count(chat: dict[str, Any]) -> int:
    raw = json.dumps(
        {"messages": chat.get("messages") or [], "tools": chat.get("tools") or []},
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    # UTF-8 bytes / 3 is deliberately safer than the previous characters / 4
    # for Chinese, JSON tool schemas, and code-heavy Agent prompts.
    return max(1, math.ceil(len(raw.encode("utf-8")) / 3))


def count_chat_tokens(
    chat: dict[str, Any], cfg: dict[str, Any] | None = None,
) -> tuple[int, str]:
    blob = cfg if isinstance(cfg, dict) else load_config()
    model_path = _target_path(blob)
    if model_path:
        try:
            tokenizer = _load_local_tokenizer(model_path)
            messages = copy.deepcopy(chat.get("messages") or [])
            tools = copy.deepcopy(chat.get("tools") or [])
            kwargs: dict[str, Any] = {
                "add_generation_prompt": True,
                "tokenize": True,
            }
            if tools:
                kwargs["tools"] = tools
            template = chat.get("chat_template_kwargs")
            if isinstance(template, dict):
                kwargs.update(template)
            tokens = tokenizer.apply_chat_template(messages, **kwargs)
            return max(1, len(tokens)), "exact_chat_template"
        except Exception:
            pass
    return _fallback_count(chat), "conservative_estimate"


def inspect_request_context(
    chat: dict[str, Any], cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    blob = cfg if isinstance(cfg, dict) else load_config()
    capabilities = context_capabilities(blob)
    input_tokens, count_method = count_chat_tokens(chat, blob)
    output_tokens = _finite_positive(chat.get("max_tokens")) or 1
    reserve = int(capabilities["reserve_tokens"])
    required = input_tokens + output_tokens + reserve
    input_limit = max(
        0,
        int(capabilities["effective_context_tokens"]) - output_tokens - reserve,
    )
    recommended = int(
        capabilities.get("recommended_context_tokens")
        or capabilities["effective_context_tokens"]
    )
    warning_tokens = int(
        capabilities.get("context_warning_tokens") or max(1, recommended * 70 // 100)
    )
    critical_tokens = int(
        capabilities.get("context_critical_tokens") or max(1, recommended * 90 // 100)
    )
    compaction_tokens = int(
        capabilities.get("compaction_trigger_tokens") or max(1, recommended * 75 // 100)
    )
    usage_ratio = input_tokens / max(1, recommended)
    if input_tokens >= critical_tokens:
        pressure = "critical"
    elif input_tokens >= warning_tokens:
        pressure = "warning"
    else:
        pressure = "normal"
    return {
        **capabilities,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "required_tokens": required,
        "available_input_tokens": input_limit,
        "count_method": count_method,
        "context_usage_ratio": round(usage_ratio, 4),
        "context_pressure": pressure,
        "recommended_context_tokens": recommended,
        "compaction_trigger_tokens": compaction_tokens,
        "context_warning_tokens": warning_tokens,
        "context_critical_tokens": critical_tokens,
        "compaction_recommended": input_tokens >= compaction_tokens,
        "accepted": required <= int(capabilities["effective_context_tokens"]),
        "history_truncated": False,
    }


def admit_request_context(
    chat: dict[str, Any], cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    details = inspect_request_context(chat, cfg)
    if not details["accepted"]:
        raise ContextWindowExceeded(details)
    return details


def validate_context_settings(
    runtime_patch: dict[str, Any], cfg: dict[str, Any] | None = None,
) -> None:
    """Reject impossible context/output combinations before persisting them."""
    blob = copy.deepcopy(cfg if isinstance(cfg, dict) else load_config())
    runtime = blob.setdefault("runtime", {})
    runtime.update(runtime_patch)
    requested = _finite_positive(runtime.get("max_context"))
    if requested is None or requested < 4096:
        raise ValueError("runtime.max_context must be at least 4096")
    reserve = int(runtime.get("context_reserve_tokens") or 0)
    if reserve < 0 or reserve > 8192:
        raise ValueError("runtime.context_reserve_tokens must be between 0 and 8192")
    output = _finite_positive(runtime.get("default_max_tokens"))
    if output is None or output > 16384:
        raise ValueError("runtime.default_max_tokens must be between 1 and 16384")
    capabilities = context_capabilities(blob)
    model_limit = _finite_positive(capabilities.get("model_context_tokens"))
    if model_limit is not None and requested > model_limit:
        raise ValueError(
            f"runtime.max_context={requested} exceeds the target tokenizer/model limit "
            f"of {model_limit}"
        )
    if output + reserve >= requested:
        raise ValueError(
            "runtime.default_max_tokens plus context_reserve_tokens must be smaller "
            "than runtime.max_context"
        )
