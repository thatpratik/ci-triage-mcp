from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from ci_triage_mcp.config import Settings

FIXTURES = Path(__file__).parent / "fixtures" / "github"
RUNBOOKS = Path(__file__).parent.parent / "runbooks"
API = "https://api.github.com"
REPO = "acme/widgets"
BLOB = "https://results-receiver.actions.githubusercontent.com/logs/job-501.txt"


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def log_text() -> str:
    return (FIXTURES / "job_501.log").read_text()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        github_token="test-token",
        state_dir=tmp_path / "state",
        allowed_repos=frozenset({REPO}),
        runbook_dirs=(RUNBOOKS,),
        max_rate_limit_wait_s=10.0,
    )


@pytest.fixture
def github_api() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/repos/{REPO}/actions/runs").respond(json=load("runs_failure.json"))
        router.get(f"{API}/repos/{REPO}/actions/runs/9001").respond(json=load("run_9001.json"))
        router.get(f"{API}/repos/{REPO}/actions/runs/9001/jobs").respond(json=load("jobs_9001.json"))
        router.get(f"{API}/repos/{REPO}/actions/jobs/501/logs").respond(302, headers={"Location": BLOB})
        router.get(BLOB, name="blob").respond(text=log_text())
        router.get(f"{API}/repos/{REPO}/actions/workflows/77/runs").respond(json=load("workflow_77_success.json"))
        router.get(url__regex=rf"{API}/repos/{REPO}/compare/.*").respond(json=load("compare.json"))
        router.get(url__regex=rf"{API}/repos/{REPO}/commits/c3c3.*/pulls").respond(json=load("pulls_bad.json"))
        router.get(url__regex=rf"{API}/repos/{REPO}/commits/b2b2.*/pulls").respond(json=load("pulls_mid.json"))
        router.get(f"{API}/search/issues", name="search").respond(json=load("search_issues.json"))
        yield router


def rate_limited(reset_in: int = 3600, now: int = 1_800_000_000) -> httpx.Response:
    return httpx.Response(
        403,
        json=load("rate_limited.json"),
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(now + reset_in)},
    )
