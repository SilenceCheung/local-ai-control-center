from backend.services.logs import is_important_line, read_log


def test_health_probe_is_not_important() -> None:
    assert not is_important_line('INFO GET /v1/models 200 1ms')
    assert not is_important_line('127.0.0.1 - "GET /v1/models HTTP/1.1" 200')


def test_queue_errors_are_important() -> None:
    assert is_important_line('ERROR local_queue_timeout after 61s')
    assert is_important_line('WARN local_queue_full waiting=2')
    assert is_important_line('duplicate_inflight rejected retry')


def test_bare_model_word_is_not_important() -> None:
    assert not is_important_line("loaded model alias Qwen3.8-27B-4bit")


def test_real_error_stays_important() -> None:
    assert is_important_line("ERROR failed to start runtime")
    assert is_important_line("Traceback (most recent call last):")


def test_unknown_category() -> None:
    assert read_log("nope")["ok"] is False
