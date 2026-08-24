#!/usr/bin/env python3
"""L6 create-file job class: empty dir + Write must land a file.

HTML is one instance. Default live case is empty_write_py.
Set LACC_L6_FULL=1 to run every case in backend.job_stability.JOB_CASES.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from productivity_matrix import level6  # noqa: E402


def main() -> int:
    row = level6()
    print(json.dumps(row, ensure_ascii=False, indent=2))
    return 0 if row.get("status") in {"pass", "skipped"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
