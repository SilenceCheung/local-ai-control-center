"""Agent job-completion class — files must land, not just HTTP 200.

This is one failure family, not an HTML-only pelican gate:

- silent max_tokens clip → length stop → user thinks the gateway crashed
- empty-directory glob (zsh nomatch) treated as fatal → never Write
- model dumps the artifact in chat instead of Write/Edit
- acceptance measured as chat text instead of disk + referee

Create-file jobs share those modes whether the file is HTML, Python, or
markdown. Ordinary edit-in-repo turns stay on the production 4096 cap
(L3 yard already covers that). Promote to artifact only when the user
asked to create a new file and requested a large budget.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

CREATE_FILE_RE = re.compile(
    r"("
    r"写入文件|写文件|落盘|新建文件|保存为|save\s+as|"
    r"(生成|写)(一份|一个|一篇).{0,32}(html|svg|页面|动画|文件|脚本|模块|readme)|"
    r"(write|create|generate)\s+(an?\s+)?(html|svg|file|script|page|module)|"
    r"(write|create|generate)\s+\S+\.(html?|svg|py|md|json|ts|tsx|js|css|txt)|"
    r"(write|create|generate|写|生成|落盘).{0,40}\.(html?|svg|py|md|json|ts|tsx|js|css|txt)|"
    r"(html|svg).{0,16}(文件|file)"
    r")",
    re.IGNORECASE,
)

_SKIP_DIR_PARTS = {".claude-home", ".runtime", ".git", ".venv", "node_modules"}

# Live L6 runs the default case unless LACC_L6_FULL=1.
# HTML is one instance of the class, not the definition.
JOB_CASES: list[dict[str, Any]] = [
    {
        "id": "empty_write_py",
        "kind": "create_file",
        "default_live": True,
        "prompt": (
            "Write a file named demo.py in this directory that prints ok. "
            "Use the Write tool. Do not only print the code in chat. "
            "If a *.py glob fails with zsh nomatch, the directory is empty — "
            "that is not an error; write the file."
        ),
        "glob": "demo.py",
        "min_bytes": 8,
        "must_contain": ["print"],
    },
    {
        "id": "empty_write_html",
        "kind": "create_file",
        "default_live": False,
        "prompt": (
            "Write a self-contained HTML file named demo.html in this directory. "
            "A short inline SVG is enough. Use the Write tool. "
            "Do not only print HTML in chat. If a *.html glob fails with zsh "
            "nomatch, the directory is empty — write the file."
        ),
        "glob": "*.html",
        "min_bytes": 256,
        "must_contain_any": ["<html", "<svg"],
    },
    {
        "id": "empty_glob_recover",
        "kind": "create_file",
        "default_live": False,
        "prompt": (
            "First list *.md. If that fails because the directory is empty, "
            "write README.md with the single line: landed. Use the Write tool."
        ),
        "glob": "README.md",
        "min_bytes": 4,
        "must_contain": ["landed"],
    },
]

PROMOTE_EXAMPLES = (
    "生成一份html，使用svg绘制鹈鹕",
    "写一个 python 文件 demo.py",
    "Write a file named demo.py that prints ok",
    "create a markdown file README.md",
    "写入文件 index.html",
    "generate an svg file",
    "落盘一份脚本 hello.py",
)

NO_PROMOTE_EXAMPLES = (
    "fix the null check in foo.py",
    "what is 2+2",
    "explain this code",
    "修一下 foo.py 的空指针",
    "read the tests and tell me why they fail",
    "Reply with exactly: ok",
)


def looks_like_create_file(text: str) -> bool:
    return bool(CREATE_FILE_RE.search(text or ""))


def job_kind(text: str) -> str:
    return "create_file" if looks_like_create_file(text) else "other"


def live_cases(*, full: bool = False) -> list[dict[str, Any]]:
    if full:
        return list(JOB_CASES)
    return [case for case in JOB_CASES if case.get("default_live")]


def _iter_matches(workdir: Path, glob_pat: str) -> list[Path]:
    if any(ch in glob_pat for ch in "*?["):
        candidates = list(workdir.glob(glob_pat))
    else:
        path = workdir / glob_pat
        candidates = [path] if path.is_file() else []
    out: list[Path] = []
    for path in candidates:
        if not path.is_file():
            continue
        if any(part in _SKIP_DIR_PARTS for part in path.parts):
            continue
        out.append(path)
    return sorted(out)


def judge_landed(workdir: Path | str, case: dict[str, Any]) -> dict[str, Any]:
    """Non-agent referee: did a create-file job actually land?"""
    root = Path(workdir)
    matches = _iter_matches(root, str(case.get("glob") or "*"))
    min_bytes = int(case.get("min_bytes") or 1)
    must = [str(item).lower() for item in (case.get("must_contain") or [])]
    must_any = [str(item).lower() for item in (case.get("must_contain_any") or [])]
    landed: list[dict[str, Any]] = []
    for path in matches:
        try:
            size = path.stat().st_size
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        blob = text.lower()
        if size < min_bytes:
            continue
        if must and any(token not in blob for token in must):
            continue
        if must_any and not any(token in blob for token in must_any):
            continue
        landed.append({"path": path.name, "bytes": size})
    return {
        "case_id": case.get("id"),
        "kind": case.get("kind") or "create_file",
        "ok": bool(landed),
        "files": landed,
        "detail": (
            f"wrote {landed[0]['path']} ({landed[0]['bytes']} bytes)"
            if landed else
            f"no landed file matching {case.get('glob')}"
        ),
    }
