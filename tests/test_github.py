from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from ci_triage_mcp.config import Settings
from ci_triage_mcp.github import GitHubClient, GitHubError, classify

from .conftest import API, BLOB, REPO, load, rate_limited


def test_classify_status_codes() -> None:
    assert classify(rate_limited(reset_in=120), now=1_800_000_000).retry_after_s == 120
    assert classify(httpx.Response(429, headers={"retry-after": "7"})).retry_after_s == 7
    assert classify(httpx.Response(401, json=load("bad_credentials.json"))).reason == "unauthorized"
    assert classify(httpx.Response(403, json={"message": "Resource not accessible by integration"})).reason == "forbidden"
    assert classify(httpx.Response(404, json=load("not_found.json"))).reason == "not_found"
    assert classify(httpx.Response(410, text="gone")).reason == "logs_expired"
    assert classify(httpx.Response(502, text="bad gateway")).reason == "upstream_error"


@pytest.mark.anyio
async def test_short_rate_limit_is_retried_once() -> None:
    waits: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)

    client = GitHubClient(Settings(github_token="t", max_rate_limit_wait_s=10), sleep=fake_sleep)
    with respx.mock() as router:
        route = router.get(f"{API}/repos/{REPO}/actions/runs").mock(
            side_effect=[httpx.Response(429, headers={"retry-after": "2"}), httpx.Response(200, json=load("pandas_runs_failure.json"))]
        )
        runs = await client.list_runs(REPO)
    assert len(runs) == 3
    assert route.call_count == 2
    assert waits == [2]


@pytest.mark.anyio
async def test_long_rate_limit_is_not_waited_for() -> None:
    waits: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)

    client = GitHubClient(Settings(github_token="t", max_rate_limit_wait_s=10), sleep=fake_sleep)
    with respx.mock() as router:
        router.get(f"{API}/repos/{REPO}/actions/runs").mock(return_value=rate_limited(reset_in=1800))
        with pytest.raises(GitHubError) as caught:
            await client.list_runs(REPO)
    assert caught.value.reason == "rate_limited"
    assert caught.value.retry_after_s is not None and caught.value.retry_after_s > 10
    assert waits == []


@pytest.mark.anyio
async def test_timeout_becomes_timeout_reason() -> None:
    client = GitHubClient(Settings(github_token="t"))
    with respx.mock() as router:
        router.get(f"{API}/repos/{REPO}/actions/runs").mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(GitHubError) as caught:
            await client.list_runs(REPO)
    assert caught.value.reason == "timeout"


@pytest.mark.anyio
async def test_log_follows_redirect_without_leaking_token_and_keeps_only_tail() -> None:
    client = GitHubClient(Settings(github_token="secret", max_log_bytes=200))
    body = "\n".join(f"line {i:04d}" for i in range(1000))
    with respx.mock() as router:
        router.get(f"{API}/repos/{REPO}/actions/jobs/501/logs").respond(302, headers={"Location": BLOB})
        blob = router.get(BLOB).respond(text=body)
        lines, total, truncated, _ = await client.job_log_tail(REPO, 501)
    assert total == 1000
    assert truncated is True
    assert lines[-1] == "line 0999"
    assert sum(len(line) + 1 for line in lines) <= 200
    assert "authorization" not in {k.lower() for k in blob.calls.last.request.headers.keys()}


@pytest.mark.anyio
async def test_expired_log_is_reported() -> None:
    client = GitHubClient(Settings(github_token="t"))
    with respx.mock() as router:
        router.get(f"{API}/repos/{REPO}/actions/jobs/501/logs").respond(410, json={"message": "Gone"})
        with pytest.raises(GitHubError) as caught:
            await client.job_log_tail(REPO, 501)
    assert caught.value.reason == "logs_expired"


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (None, "https://api.github.com"),
        ("https://github.com", "https://api.github.com"),
        ("https://api.github.com/", "https://api.github.com"),
        ("https://github.example.com", "https://github.example.com/api/v3"),
        ("https://github.example.com/api/v3/", "https://github.example.com/api/v3"),
        ("github.example.com", "https://github.example.com/api/v3"),
        ("https://octocorp.ghe.com", "https://api.octocorp.ghe.com"),
        ("https://api.octocorp.ghe.com", "https://api.octocorp.ghe.com"),
    ],
)
def test_api_base_for_github_com_ghes_and_data_residency(configured: str | None, expected: str) -> None:
    from ci_triage_mcp.config import api_base_url

    assert api_base_url(configured) == expected
    env = {"GITHUB_API_URL": configured} if configured else {}
    assert Settings.from_env(env, dotenv=Path("/nonexistent")).github_api_url == expected


@pytest.mark.anyio
async def test_requests_go_under_the_ghes_api_prefix() -> None:
    settings = Settings.from_env({"GITHUB_SERVER_URL": "https://github.example.com", "GITHUB_TOKEN": "t"}, dotenv=Path("/nonexistent"))
    client = GitHubClient(settings)
    with respx.mock() as router:
        route = router.get("https://github.example.com/api/v3/repos/acme/app/actions/runs").respond(
            json={"total_count": 0, "workflow_runs": []}
        )
        await client.list_runs("acme/app")
    assert route.called


@pytest.mark.anyio
async def test_jobs_are_paginated_past_100() -> None:
    client = GitHubClient(Settings(github_token="t"))
    jobs = [{"id": i, "name": f"job {i}", "conclusion": "failure", "steps": []} for i in range(250)]

    def page(request: httpx.Request) -> httpx.Response:
        n = int(request.url.params["page"])
        return httpx.Response(200, json={"total_count": 250, "jobs": jobs[(n - 1) * 100 : n * 100]})

    with respx.mock() as router:
        route = router.get(f"{API}/repos/{REPO}/actions/runs/1/jobs").mock(side_effect=page)
        got = await client.list_jobs(REPO, 1)
    assert len(got) == 250 and route.call_count == 3


@pytest.mark.anyio
async def test_large_log_is_fetched_as_a_byte_range_without_the_token() -> None:
    client = GitHubClient(Settings(github_token="secret", max_log_bytes=100))
    body = "".join(f"line {i:04d}\n" for i in range(1000))
    seen: list[httpx.Request] = []

    def blob(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "range" in request.headers:
            start = int(request.headers["range"].split("=")[1].rstrip("-"))
            return httpx.Response(206, content=body[start:].encode())
        return httpx.Response(200, content=body.encode(), headers={"content-length": str(len(body))})

    with respx.mock() as router:
        router.get(f"{API}/repos/{REPO}/actions/jobs/501/logs").respond(302, headers={"Location": BLOB})
        router.get(BLOB).mock(side_effect=blob)
        lines, total, truncated, total_bytes = await client.job_log_tail(REPO, 501)
    assert total_bytes == len(body) and truncated is True
    assert lines[-1] == "line 0999" and lines[0].startswith("line 09")
    assert seen[-1].headers["range"] == f"bytes={len(body) - 100}-"
    assert all("authorization" not in {k.lower() for k in r.headers.keys()} for r in seen)
