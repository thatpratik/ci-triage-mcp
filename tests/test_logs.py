from __future__ import annotations

from ci_triage_mcp.logs import error_signature, trim_log
from ci_triage_mcp.service import search_terms

from .conftest import log_text


def test_trim_keeps_error_and_context_and_drops_noise() -> None:
    lines = log_text().splitlines()
    excerpt = trim_log(lines)
    assert excerpt.total_lines == len(lines)
    assert excerpt.truncated is True
    assert "E   ModuleNotFoundError: No module named 'yaml'" in excerpt.excerpt
    assert "tests/test_case_0.py" not in excerpt.excerpt
    assert "2026-12-10T" not in excerpt.excerpt
    assert "\x1b[" not in excerpt.excerpt
    assert len(excerpt.excerpt.splitlines()) <= 51


def test_error_lines_put_real_errors_before_exit_code() -> None:
    excerpt = trim_log(log_text().splitlines())
    assert excerpt.error_lines[0] == "ERROR collecting tests/test_config.py"
    assert "E   ModuleNotFoundError: No module named 'yaml'" in excerpt.error_lines
    assert excerpt.error_lines[-1] == "Process completed with exit code 2."


def test_signature_prefers_exception_and_strips_pytest_noise() -> None:
    excerpt = trim_log(log_text().splitlines())
    signature = error_signature(excerpt.error_lines)
    assert signature == "ModuleNotFoundError: No module named 'yaml'"
    assert search_terms(signature) == "modulenotfounderror module named yaml"


def test_signature_ignores_exit_code_only() -> None:
    assert error_signature(["Process completed with exit code 1."]) is None


def test_log_without_errors_returns_tail() -> None:
    lines = [f"line {i}" for i in range(500)]
    excerpt = trim_log(lines)
    assert excerpt.error_lines == []
    assert excerpt.excerpt.splitlines()[-1] == "line 499"
    assert excerpt.truncated is True


def test_excerpt_is_capped_in_characters() -> None:
    lines = ["x" * 2000 for _ in range(30)] + ["##[error]boom"]
    excerpt = trim_log(lines, max_chars=5000)
    assert len(excerpt.excerpt) <= 5005
    assert excerpt.excerpt.endswith("##[error]boom")
