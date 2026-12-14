from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
import respx

from ci_triage_mcp.config import Settings

FIXTURES = Path(__file__).parent / "fixtures" / "github"
RECORDED = Path(__file__).parent / "fixtures" / "recorded"
RUNBOOKS = Path(__file__).parent.parent / "runbooks"
API = "https://api.github.com"
BLOB = "https://results-receiver.actions.githubusercontent.com/logs/job.txt"

CASE = RECORDED / "pandas-dev__pandas__49040804978"
REPO = "pandas-dev/pandas"
RUN_ID = 49040804978
JOB_ID = 150846485647
WORKFLOW_ID = 54497638


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def manifest(case: Path = CASE) -> dict[str, dict[str, Any]]:
    return json.loads((case / "manifest.json").read_text())


def recorded(case: Path, key_part: str) -> Any:
    entries = manifest(case)
    matches = [key for key in entries if key.endswith(key_part)] or [key for key in entries if key_part in key]
    if not matches:
        raise KeyError(key_part)
    name = entries[matches[0]]["file"]
    text = (case / name).read_text()
    return json.loads(text) if name.endswith(".json") else text


def expected(case: Path = CASE) -> dict[str, Any]:
    return json.loads((case / "expected_report.json").read_text())


def route_name(path: str, params: dict[str, str]) -> str:
    if path.endswith("/logs"):
        return f"log_{path.split('/')[-2]}"
    if "/search/issues" in path:
        return "search_pr" if "is:pull-request" in params.get("q", "") else "search_issue"
    if path.endswith("/jobs"):
        return "jobs"
    if "/workflows/" in path:
        return "good_runs"
    if "/compare/" in path:
        return "compare"
    if path.endswith("/pulls"):
        return f"pulls_{path.split('/')[-2][:8]}"
    return f"run_{path.split('/')[-1]}"


def mount_case(router: respx.MockRouter, case: Path = CASE) -> None:
    entries = manifest(case)
    paths = [key.split(" ", 1)[1].partition("?")[0] for key in entries]
    for key, meta in entries.items():
        method, url = key.split(" ", 1)
        path, _, query = url.partition("?")
        params = dict(parse_qsl(query))
        name = route_name(path, params)
        if meta.get("timeout"):
            route = router.route(method=method, url=f"{API}{path}", name=name)
            route.mock(side_effect=httpx.ReadTimeout("recorded timeout"))
            continue
        content = (case / meta["file"]).read_bytes()
        response = httpx.Response(meta["status"], headers=meta["headers"], content=content)
        if paths.count(path) > 1:
            if "/search/issues" not in path:
                name = f"{name}_{params.get('branch', len(router.routes))}"
            elif name in router.routes:
                name = f"{name}_{len(router.routes)}"
            router.route(method=method, url=f"{API}{path}", params__contains=params, name=name).mock(return_value=response)
        else:
            router.route(method=method, url=f"{API}{path}", name=name).mock(return_value=response)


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
        router.get(f"{API}/repos/{REPO}/actions/runs", name="runs").respond(json=load("pandas_runs_failure.json"))
        mount_case(router)
        yield router


def rate_limited(reset_in: int = 3600, now: int = 1_800_000_000) -> httpx.Response:
    return httpx.Response(
        403,
        json=load("rate_limited.json"),
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(now + reset_in)},
    )
