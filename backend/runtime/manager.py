"""RuntimeManager — supervises the active RuntimeProvider.

Responsibilities:
- re-attach to an already-running inference process after a control restart
- watchdog: if FAST mode crashes, automatically fall back to SAFE mode
  (user requests must not just die); records a fallback event
- DFlash advisory: if acceptance rate stays below threshold, emit a warning
  event recommending Safe Mode (advisory only, no forced switch)
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from backend.core.state import pid_alive, read_state
from backend.database.db import add_event
from backend.runtime.mlx_provider import MLXRuntimeProvider

log = logging.getLogger("lacc.runtime")

ACCEPTANCE_WARN_THRESHOLD = 0.25
ACCEPTANCE_WARN_WINDOW_S = 120


class RuntimeManager:
    def __init__(self) -> None:
        self.provider = MLXRuntimeProvider()
        self._watchdog_task: asyncio.Task | None = None
        self._low_acceptance_since: float | None = None
        self._advisory: dict[str, Any] | None = None
        self._fallback_count = 0
        self._progress_signature: tuple[Any, ...] | None = None
        self._progress_changed_at = time.monotonic()
        self._stall_failures = 0
        self._recovery_in_progress = False
        self._drain_task: asyncio.Task | None = None
        self._drain: dict[str, Any] = {"status": "idle"}

    # ---------- lifecycle passthrough ----------

    async def start(self, mode: str | None = None) -> dict[str, Any]:
        from backend.core.config import load_config, update_config
        cfg = load_config()
        mode = mode or cfg["runtime"]["mode"]
        if mode != cfg["runtime"]["mode"]:
            update_config({"runtime": {"mode": mode}})
        return await self.provider.start(mode)

    async def stop(self) -> dict[str, Any]:
        return await self.provider.stop()

    async def restart(self, mode: str | None = None) -> dict[str, Any]:
        from backend.core.config import load_config, update_config
        if mode:
            cfg = load_config()
            if mode != cfg["runtime"]["mode"]:
                update_config({"runtime": {"mode": mode}})
        load = await self._gateway_load()
        if load["busy"]:
            return await self.restart_when_idle(mode)
        return await self.provider.restart(mode)

    async def restart_when_idle(
        self, mode: str | None = None, *, timeout_s: float = 600.0,
    ) -> dict[str, Any]:
        """Schedule one drain-aware restart and return immediately.

        New requests continue to use the stable gateway. The restart starts
        only after active and queued work reaches zero, or is abandoned at the
        timeout rather than killing an Agent turn.
        """
        if self._drain_task and not self._drain_task.done():
            status = await self.status()
            status["restart_scheduled"] = True
            return status
        target_mode = mode or read_state().mode
        self._drain = {
            "status": "waiting_for_idle",
            "mode": target_mode,
            "requested_at": time.time(),
            "timeout_s": max(1.0, float(timeout_s)),
        }
        self._drain_task = asyncio.create_task(
            self._drain_and_restart(target_mode, max(1.0, float(timeout_s)))
        )
        add_event("restart_scheduled", {"mode": target_mode, "timeout_s": timeout_s})
        status = await self.status()
        status["restart_scheduled"] = True
        return status

    async def _gateway_load(self) -> dict[str, Any]:
        from backend.core.config import load_config
        cfg = load_config()
        url = f"http://{cfg['api']['host']}:{cfg['api']['port']}/gateway/stats"
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                response = await client.get(url)
                response.raise_for_status()
                payload = response.json()
            scheduler = payload.get("scheduler") if isinstance(payload, dict) else {}
            inflight = payload.get("inflight_requests") if isinstance(payload, dict) else []
            active = int((scheduler or {}).get("active") or 0)
            waiting = int((scheduler or {}).get("waiting") or 0)
            return {
                "busy": active > 0 or waiting > 0 or bool(inflight),
                "active": active,
                "waiting": waiting,
                "inflight": len(inflight or []),
                "observable": True,
            }
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            # The public gateway is the only supported admission path. If it
            # is down, inspect Fast runtime metrics for an already-running
            # request; otherwise there can be no new public Agent work to drain.
            metrics = await self.provider.metrics()
            data = metrics.get("data") if metrics.get("available") else None
            current = data.get("current_request") if isinstance(data, dict) else None
            return {
                "busy": bool(current),
                "active": 1 if current else 0,
                "waiting": 0,
                "inflight": 1 if current else 0,
                "observable": True,
                "source": "runtime_metrics" if metrics.get("available") else "gateway_down",
                "gateway_error": str(exc),
            }

    async def _drain_and_restart(self, mode: str, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        try:
            while time.monotonic() < deadline:
                load = await self._gateway_load()
                self._drain["gateway"] = load
                if load.get("observable") and not load.get("busy"):
                    self._drain["status"] = "restarting"
                    await self.provider.restart(mode)
                    self._drain.update({"status": "completed", "completed_at": time.time()})
                    add_event("restart_after_drain", {"mode": mode})
                    return
                await asyncio.sleep(0.5)
            self._drain.update({"status": "timed_out", "completed_at": time.time()})
            add_event("restart_drain_timeout", {"mode": mode, "timeout_s": timeout_s})
        except asyncio.CancelledError:
            self._drain.update({"status": "cancelled", "completed_at": time.time()})
            raise
        except Exception as exc:
            self._drain.update({
                "status": "error", "error": str(exc), "completed_at": time.time(),
            })
            log.exception("drain-aware restart failed")

    async def set_mode(self, mode: str) -> dict[str, Any]:
        """Switch safe/fast. Restarts the inference process only if running."""
        assert mode in ("safe", "fast")
        from backend.core.config import update_config
        update_config({"runtime": {"mode": mode}})
        add_event("mode_change", {"mode": mode})
        state = read_state()
        if state.status in ("running", "starting") and pid_alive(state.pid):
            return await self.provider.restart(mode)
        return await self.provider.status()

    async def status(self) -> dict[str, Any]:
        d = await self.provider.status()
        d["advisory"] = self._advisory
        d["fallback_count"] = self._fallback_count
        d["drain"] = dict(self._drain)
        return d

    # ---------- boot / watchdog ----------

    async def on_boot(self) -> None:
        """Re-attach or auto-start according to config."""
        from backend.core.config import load_config
        state = read_state()
        if state.status == "running" and pid_alive(state.pid):
            h = await self.provider.health()
            if h.get("ok"):
                log.info("re-attached to running inference pid=%s mode=%s", state.pid, state.mode)
            else:
                log.warning("stale runtime state (pid alive but unhealthy)")
        cfg = load_config()
        if cfg["runtime"].get("auto_load") and not (state.status == "running" and pid_alive(state.pid)):
            log.info("auto_load enabled -> starting runtime")
            asyncio.get_event_loop().create_task(self.start())
        self._watchdog_task = asyncio.get_event_loop().create_task(self._watchdog())

    async def shutdown(self) -> None:
        if self._watchdog_task:
            self._watchdog_task.cancel()
        if self._drain_task:
            self._drain_task.cancel()
        # NOTE: we intentionally do NOT stop the inference process here —
        # control-plane restarts must not interrupt inference.

    async def _watchdog(self) -> None:
        while True:
            try:
                await asyncio.sleep(5)
                await self._watchdog_tick()
            except asyncio.CancelledError:
                return
            except Exception:  # watchdog must never die
                log.exception("watchdog tick failed")

    async def _watchdog_tick(self) -> None:
        state = read_state()
        if state.status == "running" and not pid_alive(state.pid):
            add_event("crash", {"mode": state.mode, "pid": state.pid})
            if state.mode == "fast":
                # Automatic failover: FAST crashed -> bring service back in SAFE
                self._fallback_count += 1
                add_event("fallback", {
                    "from": "fast", "to": "safe",
                    "reason": "fast-mode inference process crashed",
                })
                log.warning("FAST mode crashed; falling back to SAFE mode")
                await self.provider.start("safe")
                self._advisory = {
                    "level": "warning",
                    "title": "DFlash runtime crashed — fell back to Safe Mode",
                    "detail": "The speculative-decoding process died and was restarted target-only. "
                              "Check Logs for the crash cause before re-enabling Fast Mode.",
                    "at": time.time(),
                }
            return

        # acceptance advisory (fast mode only)
        if state.status == "running" and state.mode == "fast":
            m = await self.provider.metrics()
            await self._watch_progress(state, m)
            acc = _extract_acceptance(m)
            if acc is not None:
                now = time.time()
                if acc < ACCEPTANCE_WARN_THRESHOLD:
                    if self._low_acceptance_since is None:
                        self._low_acceptance_since = now
                    elif now - self._low_acceptance_since > ACCEPTANCE_WARN_WINDOW_S:
                        if not (self._advisory and self._advisory.get("kind") == "low_acceptance"):
                            self._advisory = {
                                "kind": "low_acceptance",
                                "level": "warning",
                                "title": "DFlash performance is currently worse than baseline",
                                "detail": f"Draft acceptance rate has stayed below "
                                          f"{ACCEPTANCE_WARN_THRESHOLD:.0%} for over "
                                          f"{ACCEPTANCE_WARN_WINDOW_S}s. Safe Mode is recommended.",
                                "at": now,
                            }
                            add_event("warning", {"kind": "low_acceptance", "acceptance": acc})
                else:
                    self._low_acceptance_since = None
                    if self._advisory and self._advisory.get("kind") == "low_acceptance":
                        self._advisory = None

    async def _watch_progress(self, state: Any, metrics: dict[str, Any]) -> None:
        """Recover only when a live request is provably making no progress."""
        from backend.core.config import load_config

        cfg = load_config()
        rt = cfg.get("runtime") or {}
        if not bool(rt.get("hang_watchdog_enabled", True)):
            return
        data = metrics.get("data") if metrics.get("available") else None
        current = data.get("current_request") if isinstance(data, dict) else None
        if not isinstance(current, dict) or not current:
            self._progress_signature = None
            self._progress_changed_at = time.monotonic()
            self._stall_failures = 0
            if self._advisory and self._advisory.get("kind") == "runtime_stall":
                self._advisory = None
            return
        signature = (
            current.get("request_id"), current.get("state"),
            current.get("prefill_tokens_processed"), current.get("generated_tokens"),
        )
        now = time.monotonic()
        if signature != self._progress_signature:
            self._progress_signature = signature
            self._progress_changed_at = now
            self._stall_failures = 0
            return
        stall_s = max(30.0, float(rt.get("hang_watchdog_stall_s") or 180.0))
        if now - self._progress_changed_at < stall_s:
            return
        self._stall_failures += 1
        required = max(2, int(rt.get("hang_watchdog_failures") or 3))
        self._advisory = {
            "kind": "runtime_stall",
            "level": "error",
            "title": "Runtime request is not making progress",
            "detail": (
                f"Request {current.get('request_id')} has not advanced for "
                f"{now - self._progress_changed_at:.0f}s "
                f"({self._stall_failures}/{required} confirmations)."
            ),
            "at": time.time(),
        }
        if (
            self._stall_failures < required
            or not bool(rt.get("auto_recover_hung", True))
            or self._recovery_in_progress
        ):
            return
        self._recovery_in_progress = True
        try:
            add_event("runtime_stall_recovery", {
                "mode": state.mode,
                "request_id": current.get("request_id"),
                "stall_s": now - self._progress_changed_at,
            })
            # A wedged speculative path falls back to target-only service.
            await self.provider.restart("safe" if state.mode == "fast" else state.mode)
            self._fallback_count += 1 if state.mode == "fast" else 0
            self._progress_signature = None
            self._progress_changed_at = time.monotonic()
            self._stall_failures = 0
        finally:
            self._recovery_in_progress = False


def _extract_acceptance(metrics: dict[str, Any]) -> float | None:
    if not metrics.get("available"):
        return None
    data = metrics.get("data") or {}
    for key in ("acceptance_rate", "acceptance"):
        v = data.get(key)
        if isinstance(v, (int, float)):
            return float(v) if v <= 1 else float(v) / 100.0
    recents = data.get("recent_requests") or []
    vals = [r.get("acceptance_rate") for r in recents if isinstance(r.get("acceptance_rate"), (int, float))]
    if vals:
        avg = sum(vals) / len(vals)
        return avg if avg <= 1 else avg / 100.0
    return None


runtime_manager = RuntimeManager()
