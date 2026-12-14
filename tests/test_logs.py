from __future__ import annotations

from pathlib import Path

import pytest

from ci_triage_mcp.logs import error_signature, trim_log
from ci_triage_mcp.service import search_terms

from .conftest import RECORDED

REAL_LOGS = {
    "pandas-dev__pandas__49040804978": (
        "Error: failed to solve the pypi requirements of environment 'pyarrow-nightly' for platform 'osx-64-macos-13-3'",
        "failed to solve the pypi requirements",
    ),
    "pandas-dev__pandas__49365992276": (
        "ERROR: Subproject dragonbox is buildable: NO",
        "Incorrect hash for source",
    ),
    "pandas-dev__pandas__48846705540": (
        "sphinx.errors.ExtensionError: Handler function load_context at for event 'builder-inited' threw an exception exception:",
        "Read timed out",
    ),
}


def real_log(case: str) -> list[str]:
    (log,) = sorted((RECORDED / case).glob("*.log"))
    return log.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("case", sorted(REAL_LOGS))
def test_real_logs_are_cut_to_the_error(case: str) -> None:
    lines = real_log(case)
    signature, must_contain = REAL_LOGS[case]
    excerpt = trim_log(lines)
    assert len(lines) > 1000
    assert excerpt.total_lines == len(lines)
    assert excerpt.truncated is True
    assert len(excerpt.excerpt.splitlines()) <= 70
    assert len(excerpt.excerpt) <= 12_000
    assert must_contain in excerpt.excerpt
    assert "Process completed with exit code" in excerpt.excerpt
    assert not any(line[:4].isdigit() and "T" in line[:12] for line in excerpt.excerpt.splitlines())
    assert error_signature(excerpt.error_lines) == signature


def test_search_terms_drop_generic_words() -> None:
    signature = REAL_LOGS["pandas-dev__pandas__49040804978"][0]
    assert search_terms(signature) == "solve pypi requirements environment"


def test_signature_prefers_exception_with_message_over_raise_line() -> None:
    lines = ["raise ExtensionError(", "sphinx.errors.ExtensionError: Handler failed (read timeout=5)"]
    assert error_signature(lines) == "sphinx.errors.ExtensionError: Handler failed read timeout"


def test_signature_ignores_exit_code_only() -> None:
    assert error_signature(["Process completed with exit code 1."]) is None


def test_signature_keeps_numbers_inside_identifiers_and_drops_addresses() -> None:
    assert error_signature(["Error: bad platform osx-64 at 0x7f5dac7bda60 after 12 tries"]) == "Error: bad platform osx-64 at after tries"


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
