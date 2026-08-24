"""Create-file job class — not an HTML-only pelican gate."""

from __future__ import annotations

from pathlib import Path

from backend.job_stability import (
    JOB_CASES,
    NO_PROMOTE_EXAMPLES,
    PROMOTE_EXAMPLES,
    job_kind,
    judge_landed,
    live_cases,
    looks_like_create_file,
)


def test_class_covers_create_file_not_just_html() -> None:
    kinds = {case["kind"] for case in JOB_CASES}
    ids = {case["id"] for case in JOB_CASES}
    assert kinds == {"create_file"}
    assert "empty_write_py" in ids
    assert "empty_write_html" in ids
    assert "empty_glob_recover" in ids
    assert all(looks_like_create_file(str(case["prompt"])) for case in JOB_CASES)


def test_default_live_is_representative_not_html_only() -> None:
    default = live_cases(full=False)
    assert [case["id"] for case in default] == ["empty_write_py"]
    assert len(live_cases(full=True)) == len(JOB_CASES)


def test_promote_examples_are_create_file() -> None:
    for text in PROMOTE_EXAMPLES:
        assert looks_like_create_file(text), text
        assert job_kind(text) == "create_file"


def test_ordinary_edits_are_not_create_file() -> None:
    for text in NO_PROMOTE_EXAMPLES:
        assert not looks_like_create_file(text), text
        assert job_kind(text) == "other"


def test_referee_accepts_landed_file(tmp_path: Path) -> None:
    case = next(item for item in JOB_CASES if item["id"] == "empty_write_py")
    (tmp_path / "demo.py").write_text("print('ok')\n", encoding="utf-8")
    verdict = judge_landed(tmp_path, case)
    assert verdict["ok"] is True
    assert verdict["files"][0]["path"] == "demo.py"


def test_referee_rejects_chat_only_workdir(tmp_path: Path) -> None:
    case = next(item for item in JOB_CASES if item["id"] == "empty_write_py")
    (tmp_path / ".claude-home").mkdir()
    (tmp_path / ".claude-home" / "demo.py").write_text("print('ok')\n", encoding="utf-8")
    verdict = judge_landed(tmp_path, case)
    assert verdict["ok"] is False
