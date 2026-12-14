from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx
from mcp import Client

from ci_triage_mcp.config import Settings
from ci_triage_mcp.server import build_server

from .conftest import API, BLOB, REPO, rate_limited

pytestmark = pytest.mark.anyio


async def call(settings: Settings, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    async with Client(build_server(settings)) as client:
        result = await client.call_tool(tool, args)
    assert result.is_error is False, result.content
    assert result.structured_content is not None
    return result.structured_content


def reasons(payload: dict[str, Any]) -> set[tuple[str, str]]:
    return {(u["source"], u["reason"]) for u in payload["unavailable"]}


async def test_read_tools_are_read_only_and_write_tools_are_not(settings: Settings) -> None:
    async with Client(build_server(settings)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    reads = {"list_recent_runs", "get_run_failure", "search_issues", "find_suspect_changes", "search_runbooks", "triage_run"}
    writes = {"rerun_failed_jobs", "open_or_comment_issue"}
    assert set(tools) == reads | writes
    assert all(tools[name].annotations.read_only_hint for name in reads)
    assert not any(tools[name].annotations.read_only_hint for name in writes)
    assert all(tools[name].annotations.idempotent_hint for name in writes)


async def test_list_recent_runs(settings: Settings, github_api: respx.MockRouter) -> None:
    out = await call(settings, "list_recent_runs", {"repo": REPO, "branch": "main"})
    assert [r["id"] for r in out["runs"]] == [9001, 8990]
    assert out["runs"][0]["commit_title"] == "Load settings from YAML"
    assert out["unavailable"] == []
    sent = github_api.calls.last.request
    assert sent.url.params["status"] == "failure" and sent.url.params["branch"] == "main"
    assert sent.headers["authorization"] == "Bearer test-token"


async def test_triage_run_happy_path(settings: Settings, github_api: respx.MockRouter) -> None:
    out = await call(settings, "triage_run", {"repo": REPO, "run_id": 9001})
    assert out["unavailable"] == []
    assert [j["name"] for j in out["failed_jobs"]] == ["test (3.12)"]
    assert out["failed_jobs"][0]["failed_steps"] == [{"number": 4, "name": "Run tests", "conclusion": "failure"}]
    assert "No module named 'yaml'" in out["failed_jobs"][0]["log"]["excerpt"]
    assert out["error_signature"] == "ModuleNotFoundError: No module named 'yaml'"
    assert [i["number"] for i in out["related_issues"]] == [17, 42]
    assert out["related_issues"][1]["is_pull_request"] is True
    assert out["last_good_sha"].startswith("a1a1")
    assert [c["title"] for c in out["suspect_commits"]] == ["Load settings from YAML", "Refactor settings loader"]
    assert out["suspect_commits"][0]["pull_requests"] == [42]
    assert out["runbooks"][0]["heading"] == "ModuleNotFoundError in CI but not locally"
    assert github_api["search"].calls.last.request.url.params["q"] == f"repo:{REPO} modulenotfounderror module named yaml"


async def test_triage_with_issue_search_rate_limited_keeps_the_rest(
    settings: Settings, github_api: respx.MockRouter
) -> None:
    github_api["search"].mock(return_value=rate_limited(reset_in=1800))
    out = await call(settings, "triage_run", {"repo": REPO, "run_id": 9001})
    assert reasons(out) == {("github_issues", "rate_limited")}
    assert out["related_issues"] == []
    assert out["failed_jobs"][0]["log"] is not None
    assert out["suspect_commits"]
    assert out["runbooks"]


async def test_expired_log_still_returns_jobs_and_steps(settings: Settings, github_api: respx.MockRouter) -> None:
    github_api.get(f"{API}/repos/{REPO}/actions/jobs/501/logs").respond(410, json={"message": "Gone"})
    out = await call(settings, "get_run_failure", {"repo": REPO, "run_id": 9001})
    assert reasons(out) == {("github_actions", "logs_expired")}
    assert out["failed_jobs"][0]["log"] is None
    assert out["failed_jobs"][0]["failed_steps"][0]["name"] == "Run tests"
    assert "job 501 (test (3.12))" in out["unavailable"][0]["detail"]
    assert not github_api["blob"].called


async def test_triage_without_logs_falls_back_to_step_names(settings: Settings, github_api: respx.MockRouter) -> None:
    github_api.get(f"{API}/repos/{REPO}/actions/jobs/501/logs").respond(410, json={"message": "Gone"})
    out = await call(settings, "triage_run", {"repo": REPO, "run_id": 9001})
    assert out["error_signature"] is None
    assert ("github_actions", "logs_expired") in reasons(out)
    assert out["suspect_commits"]
    assert github_api["search"].calls.last.request.url.params["q"] == f"repo:{REPO} run tests"


async def test_bad_token_reports_unauthorized_everywhere(settings: Settings) -> None:
    with respx.mock() as router:
        router.route(host="api.github.com").respond(401, json={"message": "Bad credentials"})
        out = await call(settings, "triage_run", {"repo": REPO, "run_id": 9001})
    assert out["run"] is None and out["failed_jobs"] == []
    assert reasons(out) == {("github_actions", "unauthorized")}


async def test_github_down_still_answers_runbooks(settings: Settings) -> None:
    with respx.mock() as router:
        router.route(host="api.github.com").mock(side_effect=httpx.ConnectError("down"))
        runs = await call(settings, "list_recent_runs", {"repo": REPO})
        books = await call(settings, "search_runbooks", {"query": "exit code 137"})
    assert reasons(runs) == {("github_actions", "upstream_error")}
    assert books["results"][0]["heading"] == "Process completed with exit code 137"


async def test_repo_outside_allow_list_is_refused_without_calling_github(settings: Settings) -> None:
    with respx.mock(assert_all_called=False) as router:
        any_call = router.route().respond(200, json={})
        out = await call(settings, "triage_run", {"repo": "someone/else", "run_id": 1})
        bad = await call(settings, "search_issues", {"repo": "not a repo", "query": "x"})
    assert reasons(out) == {("github_actions", "repo_not_allowed")}
    assert reasons(bad) == {("github_issues", "invalid_input")}
    assert not any_call.called


async def test_no_earlier_success_is_reported(settings: Settings, github_api: respx.MockRouter) -> None:
    github_api.get(f"{API}/repos/{REPO}/actions/workflows/77/runs").respond(json={"total_count": 0, "workflow_runs": []})
    out = await call(settings, "find_suspect_changes", {"repo": REPO, "run_id": 9001})
    assert out["commits"] == [] and out["failing_sha"].startswith("c3c3")
    assert reasons(out) == {("github_actions", "not_found")}


async def test_search_issues_strips_qualifier_syntax(settings: Settings, github_api: respx.MockRouter) -> None:
    await call(settings, "search_issues", {"repo": REPO, "query": 'repo:other/x "flaky" test', "state": "open"})
    assert github_api["search"].calls.last.request.url.params["q"] == f"repo:{REPO} repo other/x flaky test state:open"


async def test_log_403_without_token_explains_that_logs_need_one(github_api: respx.MockRouter) -> None:
    github_api.get(f"{API}/repos/{REPO}/actions/jobs/501/logs").respond(
        403, json={"message": "Must have admin rights to Repository."}
    )
    out = await call(Settings(allowed_repos=frozenset({REPO})), "get_run_failure", {"repo": REPO, "run_id": 9001})
    assert reasons(out) == {("github_actions", "forbidden")}
    assert "needs a GITHUB_TOKEN" in out["unavailable"][0]["detail"]
