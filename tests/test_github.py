from __future__ import annotations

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
        lines, total, truncated = await client.job_log_tail(REPO, 501)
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
