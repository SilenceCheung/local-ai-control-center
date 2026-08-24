#!/usr/bin/env python3
"""Report client version drift and cheap gateway contract availability.

This does not generate tokens or load the model. It is safe to run during a
work session and deliberately keeps client-version evidence separate from
external MCP authentication warnings.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "config" / "agent-contracts.yaml"


def _version(command: str | None) -> dict[str, Any]:
    if not command:
        return {"installed": None, "status": "manual"}
    binary = shutil.which(command)
    if not binary:
        return {"installed": False, "command": command, "status": "missing"}
    try:
        result = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=10,
            check=False,
        )
        text = ((result.stdout or "") + "\n" + (result.stderr or "")).strip().splitlines()
        first = text[0] if text else ""
        match = re.search(r"\d+(?:\.\d+){1,3}", first)
        return {
            "installed": True, "binary": binary, "raw": first,
            "version": match.group(0) if match else None,
            "status": "detected" if result.returncode == 0 else "version_error",
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {"installed": True, "binary": binary, "status": "version_error", "error": str(exc)}


def _probe(origin: str, endpoints: list[str]) -> dict[str, Any]:
    results: dict[str, Any] = {}
    with httpx.Client(timeout=3, trust_env=False) as client:
        for endpoint in endpoints:
            # POST contracts are represented by health-safe discovery rather
            # than sending a model request during a user's live Agent turn.
            if endpoint == "/v1/models":
                try:
                    response = client.get(origin + endpoint)
                    results[endpoint] = response.status_code
                except httpx.HTTPError as exc:
                    results[endpoint] = f"unreachable: {exc}"
            else:
                results[endpoint] = "declared; run productivity_matrix.py for E2E"
    return results


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true", help="probe GET /v1/models")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    spec = yaml.safe_load(CONTRACTS.read_text(encoding="utf-8"))
    origin = str(spec["gateway_origin"])
    rows: dict[str, Any] = {}
    drift = False
    for name, contract in spec["clients"].items():
        detected = _version(contract.get("command"))
        expected = str(contract.get("validated_version"))
        current = detected.get("version")
        status = detected.get("status")
        if current and expected not in ("manual", current):
            status = "version_drift_requires_e2e"
            drift = True
        row = {**contract, **detected, "status": status}
        if args.probe:
            row["endpoint_probe"] = _probe(origin, list(contract.get("endpoints") or []))
        rows[name] = row
    payload = {"schema_version": spec["schema_version"], "clients": rows, "drift": drift}
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for name, row in rows.items():
            print(f"{name:12} {row.get('version') or '-':10} {row.get('status')}")
        print("gate:", "RE-RUN E2E" if drift else "NO VERSION DRIFT")
    return 2 if drift else 0


if __name__ == "__main__":
    raise SystemExit(main())
