from __future__ import annotations

from pathlib import Path

from ci_triage_mcp.config import Settings
from ci_triage_mcp.github import GitHubClient
from ci_triage_mcp.runbooks import RunbookIndex, split_sections
from ci_triage_mcp.service import TriageService

from .conftest import RUNBOOKS


def test_sections_split_on_headings_and_ignore_code_fences() -> None:
    md = "# Title\nintro\n## A\nalpha\n```\n# not a heading\n```\n## B\nbeta\n"
    sections = split_sections("docs/x.md", md)
    assert [s.heading for s in sections] == ["Title", "A", "B"]
    assert "# not a heading" in sections[1].text


def test_search_finds_the_matching_section() -> None:
    index, problems = RunbookIndex.from_dirs((RUNBOOKS,))
    assert problems == []
    hits = index.search("ModuleNotFoundError: No module named 'yaml'")
    assert hits[0].heading == "ModuleNotFoundError in CI but not locally"
    assert hits[0].path == "runbooks/python-dependencies.md"


def test_search_exit_code_137() -> None:
    index, _ = RunbookIndex.from_dirs((RUNBOOKS,))
    assert index.search("exit code 137")[0].heading == "Process completed with exit code 137"


def test_no_match_returns_empty() -> None:
    index, _ = RunbookIndex.from_dirs((RUNBOOKS,))
    assert index.search("kubernetes helm chart") == []
    assert index.search("") == []


def test_unconfigured_and_missing_dirs_are_reported(tmp_path: Path) -> None:
    unconfigured = TriageService(Settings(), GitHubClient(Settings())).search_runbooks("anything", 3)
    assert unconfigured.unavailable[0].reason == "not_configured"
    missing = Settings(runbook_dirs=(tmp_path / "nope", RUNBOOKS))
    result = TriageService(missing, GitHubClient(missing)).search_runbooks("flaky test", 3)
    assert result.results
    assert result.unavailable[0].reason == "not_found"
