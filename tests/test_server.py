from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from mcp import Client

from ci_triage_mcp.config import Settings
from ci_triage_mcp.server import build_server

from .conftest import API, JOB_ID, REPO, RUN_ID, WORKFLOW_ID, expected, load, rate_limited

pytestmark = pytest.mark.anyio

SIGNATURE = "Error: failed to solve the pypi requirements of environment 'pyarrow-nightly' for platform 'osx-64-macos-13-3'"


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
    assert [r["id"] for r in out["runs"]] == [49365992276, 49263589226, 49263588920]
    assert out["runs"][0]["commit_title"] == "DOC: remove the unused PDF (LaTeX) build of the documentation (#73069)"
    assert out["unavailable"] == []
    sent = github_api["runs"].calls.last.request
    assert sent.url.params["status"] == "failure" and sent.url.params["branch"] == "main"
    assert sent.headers["authorization"] == "Bearer test-token"


async def test_triage_run_on_a_real_failure(settings: Settings, github_api: respx.MockRouter) -> None:
    out = await call(settings, "triage_run", {"repo": REPO, "run_id": RUN_ID})
    assert out["unavailable"] == []
    assert [j["name"] for j in out["failed_jobs"]] == ["Pyarrow Nightly"]
    assert out["failed_jobs"][0]["failed_steps"][0]["name"] == "Create virtual environment with Pixi"
    assert "failed to solve the pypi requirements" in out["failed_jobs"][0]["log"]["excerpt"]
    assert out["error_signature"] == SIGNATURE
    assert out["related_issues"][0]["number"] == 72980
    assert out["related_issues"][0]["title"].startswith("CI: Pyarrow Nightly job fails at `pixi update`")
    assert out["last_good_sha"].startswith("ab75e0ff")
    assert [c["pull_requests"] for c in out["suspect_commits"]] == [[72979], [72920], [72971]]
    issue_q = github_api["search_issue"].calls.last.request.url.params["q"]
    pr_q = github_api["search_pr"].calls.last.request.url.params["q"]
    assert issue_q == f"repo:{REPO} solve pypi requirements environment is:issue"
    assert pr_q == f"repo:{REPO} solve pypi requirements environment is:pull-request"


async def test_triage_with_issue_search_rate_limited_keeps_the_rest(
    settings: Settings, github_api: respx.MockRouter
) -> None:
    github_api["search_issue"].mock(return_value=rate_limited(reset_in=1800))
    github_api["search_pr"].mock(return_value=rate_limited(reset_in=1800))
    out = await call(settings, "triage_run", {"repo": REPO, "run_id": RUN_ID})
    assert reasons(out) == {("github_issues", "rate_limited")}
    assert len(out["unavailable"]) == 1
    assert out["related_issues"] == []
    assert out["failed_jobs"][0]["log"] is not None
    assert len(out["suspect_commits"]) == 3


async def test_expired_log_still_returns_jobs_and_steps(settings: Settings, github_api: respx.MockRouter) -> None:
    github_api[f"log_{JOB_ID}"].respond(410, json={"message": "Gone"})
    out = await call(settings, "get_run_failure", {"repo": REPO, "run_id": RUN_ID})
    assert reasons(out) == {("github_actions", "logs_expired")}
    assert out["failed_jobs"][0]["log"] is None
    assert out["failed_jobs"][0]["failed_steps"][0]["name"] == "Create virtual environment with Pixi"
    assert f"job {JOB_ID} (Pyarrow Nightly)" in out["unavailable"][0]["detail"]


async def test_triage_without_logs_falls_back_to_step_names(settings: Settings, github_api: respx.MockRouter) -> None:
    github_api[f"log_{JOB_ID}"].respond(410, json={"message": "Gone"})
    search = github_api.get(f"{API}/search/issues", name="any_search").respond(
        json={"total_count": 0, "incomplete_results": False, "items": []}
    )
    out = await call(settings, "triage_run", {"repo": REPO, "run_id": RUN_ID})
    assert out["error_signature"] is None
    assert ("github_actions", "logs_expired") in reasons(out)
    assert len(out["suspect_commits"]) == 3
    queries = [c.request.url.params["q"] for c in search.calls]
    assert f"repo:{REPO} create virtual environment pixi is:issue" in queries
    assert f"repo:{REPO} create virtual is:issue" in queries


async def test_bad_token_reports_unauthorized_everywhere(settings: Settings) -> None:
    with respx.mock() as router:
        router.route(host="api.github.com").respond(401, json=load("bad_credentials.json"))
        out = await call(settings, "triage_run", {"repo": REPO, "run_id": RUN_ID})
    assert out["run"] is None and out["failed_jobs"] == []
    assert reasons(out) == {("github_actions", "unauthorized")}
    assert "Bad credentials" in out["unavailable"][0]["detail"]


async def test_unknown_run_is_not_found(settings: Settings) -> None:
    with respx.mock() as router:
        router.route(host="api.github.com").respond(404, json=load("not_found.json"))
        out = await call(settings, "get_run_failure", {"repo": REPO, "run_id": 1})
    assert reasons(out) == {("github_actions", "not_found")}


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
    github_api["good_runs"].respond(json={"total_count": 0, "workflow_runs": []})
    github_api.get(f"{API}/repos/{REPO}").respond(json={"default_branch": "main"})
    out = await call(settings, "find_suspect_changes", {"repo": REPO, "run_id": RUN_ID})
    assert out["commits"] == [] and out["failing_sha"] == expected()["run"]["head_sha"]
    assert reasons(out) == {("github_actions", "not_found")}
    sent = github_api["good_runs"].calls.last.request
    assert sent.url.path.endswith(f"/workflows/{WORKFLOW_ID}/runs")
    assert sent.url.params["created"] == f"<{expected()['run']['created_at']}"


async def test_search_issues_strips_qualifier_syntax(settings: Settings) -> None:
    with respx.mock() as router:
        search = router.get(f"{API}/search/issues").respond(json={"total_count": 0, "incomplete_results": False, "items": []})
        await call(settings, "search_issues", {"repo": REPO, "query": 'repo:other/x "flaky" test', "state": "open"})
    queries = sorted(c.request.url.params["q"] for c in search.calls)
    assert queries == [
        f"repo:{REPO} repo other/x flaky test state:open is:issue",
        f"repo:{REPO} repo other/x flaky test state:open is:pull-request",
    ]


async def test_log_403_without_token_explains_that_logs_need_one(github_api: respx.MockRouter) -> None:
    github_api[f"log_{JOB_ID}"].respond(403, json={"message": "Must have admin rights to Repository."})
    out = await call(Settings(allowed_repos=frozenset({REPO})), "get_run_failure", {"repo": REPO, "run_id": RUN_ID})
    assert reasons(out) == {("github_actions", "forbidden")}
    assert "needs a GITHUB_TOKEN" in out["unavailable"][0]["detail"]


def test_allow_list_denies_by_default_and_supports_owner_patterns() -> None:
    assert not Settings().repo_allowed(REPO)
    assert Settings(allowed_repos=frozenset({"pandas-dev/*"})).repo_allowed("Pandas-Dev/pandas")
    assert Settings(allowed_repos=frozenset({"pandas-dev/*"})).repo_allowed("pandas-dev/pandas-stubs")
    assert not Settings(allowed_repos=frozenset({"pandas-dev/*"})).repo_allowed("pandas/pandas-dev")
    assert not Settings(allowed_repos=frozenset({"pandas-dev/pandas"})).repo_allowed("pandas-dev/pandas-stubs")
    assert Settings.from_env({"CI_TRIAGE_REPOS": "a/b, c/*"}, dotenv=Path("/nonexistent")).allowed_repos == frozenset({"a/b", "c/*"})


async def test_empty_allow_list_refuses_reads(settings: Settings) -> None:
    import dataclasses

    with respx.mock(assert_all_called=False) as router:
        any_call = router.route().respond(200, json={})
        out = await call(dataclasses.replace(settings, allowed_repos=frozenset()), "list_recent_runs", {"repo": REPO})
    assert reasons(out) == {("github_actions", "repo_not_allowed")}
    assert "CI_TRIAGE_REPOS is empty" in out["unavailable"][0]["detail"]
    assert not any_call.called


async def test_large_matrix_run_is_summarised_by_step_and_signature(settings: Settings) -> None:
    from .conftest import RECORDED, mount_case

    big = RECORDED / "pandas-dev__pandas__49305778162"
    with respx.mock(assert_all_called=False) as router:
        mount_case(router, big)
        out = await call(settings, "get_run_failure", {"repo": REPO, "run_id": 49305778162})
    assert out["failed_job_count"] == 34
    assert len(out["failed_jobs"]) == 20
    assert sum(1 for j in out["failed_jobs"] if j["log"]) == 6
    groups = [(g["step"], g["job_count"], g["error_signature"]) for g in out["failure_groups"]]
    assert sum(g[1] for g in groups) == 34
    assert groups[0] == ("Test (not single_cpu)", 16, "AssertionError: DataFrame are different")
    assert ("Create virtual environment with Pixi", 2) in [(g[0], g[1]) for g in groups]
    assert ("github_actions", "partial") in reasons(out)



async def test_branch_failure_falls_back_to_default_branch_baseline(settings: Settings) -> None:
    import dataclasses

    from .conftest import RECORDED, mount_case

    case = RECORDED / "thatpratik__ai-helpdesk__49418971999"
    s = dataclasses.replace(settings, allowed_repos=frozenset({"thatpratik/ai-helpdesk"}))
    with respx.mock(assert_all_called=False) as router:
        mount_case(router, case)
        out = await call(s, "triage_run", {"repo": "thatpratik/ai-helpdesk", "run_id": 49418971999})
    assert out["run"]["branch"] == "demo/ci-red-parse-category"
    assert out["baseline_branch"] == "main"
    assert [c["title"] for c in out["suspect_commits"]] == ["Simplify category parsing"]
    assert out["error_signature"] == "parseCategory accepts a known category with whitespace and case noise"
    assert out["unavailable"] == []


async def test_green_run_triage_reports_nothing_missing(settings: Settings) -> None:
    import dataclasses

    from .conftest import RECORDED, mount_case

    s = dataclasses.replace(settings, allowed_repos=frozenset({"thatpratik/ai-helpdesk"}))
    with respx.mock(assert_all_called=False) as router:
        mount_case(router, RECORDED / "thatpratik__ai-helpdesk__49418423824")
        out = await call(s, "triage_run", {"repo": "thatpratik/ai-helpdesk", "run_id": 49418423824})
    assert out["run"]["conclusion"] == "success"
    assert out["failed_job_count"] == 0 and out["unavailable"] == []


async def test_get_run_failure_keeps_all_excerpts_under_one_budget(settings: Settings) -> None:
    from .conftest import RECORDED, mount_case

    with respx.mock(assert_all_called=False) as router:
        mount_case(router, RECORDED / "pandas-dev__pandas__49305778162")
        out = await call(settings, "get_run_failure", {"repo": REPO, "run_id": 49305778162, "excerpt_chars": 12000})
    excerpts = [len(j["log"]["excerpt"]) for j in out["failed_jobs"] if j["log"]]
    assert len(excerpts) == 6
    assert sum(excerpts) <= 9000 + 6 * 10
    import json

    assert len(json.dumps(out)) < 30000
