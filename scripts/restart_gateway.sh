#!/bin/bash
# Restart inference gateway on 8080 only. Never Stop / restart 18080.
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python cli/local_ai.py restart-gateway
