from __future__ import annotations

import dataclasses
import json
from typing import Any

import anyio
import httpx
import pytest
import respx
from mcp import Client

from ci_triage_mcp.config import Settings
from ci_triage_mcp.server import build_server
from ci_triage_mcp.writes import signature_key

from .conftest import API, REPO, RUN_ID, recorded, CASE

pytestmark = pytest.mark.anyio

SIG = "Error: failed to solve the pypi requirements of environment 'pyarrow-nightly' for platform 'osx-64-macos-13-3'"
RUN_URL = f"{API}/repos/{REPO}/actions/runs/{RUN_ID}"
RERUN = f"{RUN_URL}/rerun-failed-jobs"


def run_json(**changes: Any) -> dict[str, Any]:
    return {**recorded(CASE, f"/actions/runs/{RUN_ID}"), **changes}


def with_scopes(settings: Settings, *scopes: str, **changes: Any) -> Settings:
    return dataclasses.replace(settings, stdio_scopes=frozenset(scopes), **changes)


async def call_many(settings: Settings, tool: str, calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    async with Client(build_server(settings)) as client:
        for args in calls:
            result = await client.call_tool(tool, args)
            assert result.is_error is False, result.content
            out.append(result.structured_content)
    return out


async def test_rerun_happens_once_per_attempt(settings: Settings, github_api: respx.MockRouter) -> None:
    post = github_api.post(RERUN).respond(201)
    first, second = await call_many(
        with_scopes(settings, "ci:read", "ci:rerun"), "rerun_failed_jobs", [{"repo": REPO, "run_id": RUN_ID}] * 2
    )
    assert first["outcome"] == "rerun_requested"
    assert second["outcome"] == "already_requested"
    assert first["idempotency_key"] == second["idempotency_key"] == f"rerun:{REPO}:{RUN_ID}:1"
    assert post.call_count == 1


async def test_concurrent_reruns_post_once(settings: Settings, github_api: respx.MockRouter) -> None:
    post = github_api.post(RERUN).respond(201)
    outcomes: list[str] = []
    async with Client(build_server(with_scopes(settings, "ci:rerun"))) as client:

        async def one() -> None:
            result = await client.call_tool("rerun_failed_jobs", {"repo": REPO, "run_id": RUN_ID})
            outcomes.append(result.structured_content["outcome"])

        async with anyio.create_task_group() as tg:
            for _ in range(5):
                tg.start_soon(one)
    assert sorted(outcomes) == ["already_requested"] * 4 + ["rerun_requested"]
    assert post.call_count == 1


async def test_new_attempt_can_be_rerun_again(settings: Settings, github_api: respx.MockRouter) -> None:
    post = github_api.post(RERUN).respond(201)
    s = with_scopes(settings, "ci:rerun")
    await call_many(s, "rerun_failed_jobs", [{"repo": REPO, "run_id": RUN_ID}])
    github_api[f"run_{RUN_ID}"].respond(json=run_json(run_attempt=2))
    (second,) = await call_many(s, "rerun_failed_jobs", [{"repo": REPO, "run_id": RUN_ID}])
    assert second["outcome"] == "rerun_requested"
    assert post.call_count == 2


async def test_rerun_skips_runs_in_progress_and_green_runs(settings: Settings, github_api: respx.MockRouter) -> None:
    post = github_api.post(RERUN).respond(201)
    s = with_scopes(settings, "ci:rerun")
    github_api[f"run_{RUN_ID}"].respond(json=run_json(status="in_progress", conclusion=None))
    (busy,) = await call_many(s, "rerun_failed_jobs", [{"repo": REPO, "run_id": RUN_ID}])
    github_api[f"run_{RUN_ID}"].respond(json=run_json(conclusion="success"))
    (green,) = await call_many(s, "rerun_failed_jobs", [{"repo": REPO, "run_id": RUN_ID}])
    assert busy["outcome"] == "run_in_progress" and green["outcome"] == "run_not_failed"
    assert not post.called


@pytest.mark.parametrize(
    ("scopes", "changes", "reason"),
    [
        (("ci:read", "issues:write"), {}, "missing_scope"),
        (("ci:rerun",), {"allowed_repos": frozenset()}, "repo_not_allowed"),
        (("ci:rerun",), {"disabled_sources": frozenset({"github_actions"})}, "disabled"),
    ],
)
async def test_rerun_refusals_make_no_calls(settings: Settings, scopes: tuple[str, ...], changes: dict, reason: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        any_call = router.route().respond(200, json={})
        (out,) = await call_many(with_scopes(settings, *scopes, **changes), "rerun_failed_jobs", [{"repo": REPO, "run_id": RUN_ID}])
    assert out["outcome"] == "refused"
    assert out["unavailable"][0]["reason"] == reason
    assert not any_call.called


async def test_rerun_failure_is_reported(settings: Settings, github_api: respx.MockRouter) -> None:
    github_api.post(RERUN).respond(
        403, json={"message": "Resource not accessible by personal access token"}
    )
    s = with_scopes(settings, "ci:rerun")
    (out,) = await call_many(s, "rerun_failed_jobs", [{"repo": REPO, "run_id": RUN_ID}])
    assert out["outcome"] == "failed" and out["unavailable"][0]["reason"] == "forbidden"
    store = s.state_dir / "store.json"
    assert not store.exists() or "write:" not in store.read_text()


MARKER = signature_key(SIG)


def issue_routes(router: respx.MockRouter, existing: list[dict[str, Any]] | None = None) -> dict[str, respx.Route]:
    router.get(
        f"{API}/search/issues", params__contains={"q": f"repo:{REPO} {MARKER} in:body is:issue is:open"}, name="marker_search"
    ).respond(json={"total_count": len(existing or []), "incomplete_results": False, "items": existing or []})
    jobs = recorded(CASE, f"/actions/runs/{RUN_ID}/jobs?filter=latest&page=1&per_page=100")
    for other in (RUN_ID + 1, RUN_ID + 2):
        router.get(f"{RUN_URL[: -len(str(RUN_ID))]}{other}").respond(json=run_json(id=other))
        router.get(f"{RUN_URL[: -len(str(RUN_ID))]}{other}/jobs").respond(json=jobs)
    return {
        "create": router.post(f"{API}/repos/{REPO}/issues").respond(
            201, json={"number": 55, "html_url": f"https://github.com/{REPO}/issues/55"}
        ),
        "comments": router.get(url__regex=rf"{API}/repos/{REPO}/issues/\d+/comments").respond(json=[]),
        "comment": router.post(url__regex=rf"{API}/repos/{REPO}/issues/\d+/comments").respond(201, json={"id": 1}),
    }


def issue_args(run_id: int, title: str = "CI: pixi cannot solve pyarrow-nightly") -> dict[str, Any]:
    return {"repo": REPO, "title": title, "body": "Evidence...", "run_id": run_id}


async def test_issue_opened_once_then_commented_once_per_run(settings: Settings, github_api: respx.MockRouter) -> None:
    routes = issue_routes(github_api)
    outs = await call_many(
        with_scopes(settings, "ci:read", "issues:write"),
        "open_or_comment_issue",
        [issue_args(RUN_ID), issue_args(RUN_ID, "Reworded title"), issue_args(RUN_ID + 1), issue_args(RUN_ID + 1)],
    )
    assert [o["outcome"] for o in outs] == ["issue_opened", "already_commented", "commented", "already_commented"]
    assert routes["create"].call_count == 1 and routes["comment"].call_count == 1
    created = json.loads(routes["create"].calls.last.request.content)
    assert MARKER in created["body"] and SIG in created["body"] and created["labels"] == ["ci-triage"]
    assert all(o["issue_number"] == 55 for o in outs)


async def test_existing_issue_found_by_search_after_state_is_lost(settings: Settings, github_api: respx.MockRouter) -> None:
    existing = [{"number": 17, "html_url": f"https://github.com/{REPO}/issues/17", "body": f"old\n\nci-triage signature `{MARKER}`"}]
    routes = issue_routes(github_api, existing)
    routes["comments"].respond(json=[{"body": f"earlier\n\nci-triage `{MARKER}-run-{RUN_ID}`"}])
    outs = await call_many(
        with_scopes(settings, "ci:read", "issues:write"), "open_or_comment_issue", [issue_args(RUN_ID), issue_args(RUN_ID + 2)]
    )
    assert [o["outcome"] for o in outs] == ["already_commented", "commented"]
    assert not routes["create"].called
    assert routes["comment"].call_count == 1


async def test_issue_for_a_green_or_unknown_run_is_refused(settings: Settings, github_api: respx.MockRouter) -> None:
    routes = issue_routes(github_api)
    github_api.get(RUN_URL + "/jobs").respond(json={"total_count": 0, "jobs": []})
    (no_read,) = await call_many(with_scopes(settings, "issues:write"), "open_or_comment_issue", [issue_args(RUN_ID)])
    s = with_scopes(settings, "ci:read", "issues:write")
    (green,) = await call_many(s, "open_or_comment_issue", [issue_args(RUN_ID)])
    github_api.get(RUN_URL).respond(404, json={"message": "Not Found"})
    (missing,) = await call_many(s, "open_or_comment_issue", [issue_args(RUN_ID)])
    assert no_read["outcome"] == "refused" and no_read["unavailable"][0]["reason"] == "missing_scope"
    assert green["outcome"] == "refused" and "no failed jobs" in green["detail"]
    assert missing["outcome"] == "failed" and missing["unavailable"][0]["reason"] == "not_found"
    assert not routes["create"].called


async def test_issue_write_needs_scope(settings: Settings) -> None:
    with respx.mock(assert_all_called=False) as router:
        any_call = router.route().respond(200, json={})
        (out,) = await call_many(with_scopes(settings, "ci:read", "issues:read"), "open_or_comment_issue", [issue_args(1)])
    assert out["outcome"] == "refused" and out["unavailable"][0]["reason"] == "missing_scope"
    assert not any_call.called


async def test_read_tools_check_their_scopes_and_switches(settings: Settings, github_api: respx.MockRouter) -> None:
    async with Client(build_server(with_scopes(settings, "ci:read"))) as client:
        issues = (await client.call_tool("search_issues", {"repo": REPO, "query": "yaml"})).structured_content
        triage = (await client.call_tool("triage_run", {"repo": REPO, "run_id": RUN_ID})).structured_content
    assert issues["unavailable"][0]["reason"] == "missing_scope"
    assert triage["failed_jobs"] and triage["suspect_commits"]
    assert all(c["pull_requests"] == [] for c in triage["suspect_commits"])
    assert {(u["source"], u["reason"]) for u in triage["unavailable"]} == {("github_issues", "missing_scope")}

    off = with_scopes(settings, "ci:read", "issues:read", disabled_sources=frozenset({"runbooks", "github_issues"}))
    async with Client(build_server(off)) as client:
        triage = (await client.call_tool("triage_run", {"repo": REPO, "run_id": RUN_ID})).structured_content
    assert triage["runbooks"] == [] and triage["related_issues"] == []
    assert {(u["source"], u["reason"]) for u in triage["unavailable"]} == {("github_issues", "disabled"), ("runbooks", "disabled")}
    assert not github_api["search_issue"].called and not github_api["search_pr"].called
