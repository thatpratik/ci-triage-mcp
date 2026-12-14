from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .config import Settings
from .github import GitHubClient
from .models import IssueSearch, RecentRuns, RunbookSearch, RunFailure, SuspectChanges, TriageReport
from .service import TriageService

INSTRUCTIONS = """\
Tools for triaging failing GitHub Actions builds. Start with triage_run when you have a run id, or
list_recent_runs to find one. Every result has an `unavailable` list: when a source failed (rate limit,
expired logs, missing token, timeout) the rest of the result is still valid, and you should say which
source was missing instead of guessing what it would have shown. All tools are read-only."""

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

Repo = Annotated[str, Field(description="GitHub repository as owner/name")]
RunId = Annotated[int, Field(description="GitHub Actions workflow run id")]


def build_server(settings: Settings, github: GitHubClient | None = None) -> MCPServer:
    client = github or GitHubClient(settings)
    service = TriageService(settings, client)

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        try:
            yield None
        finally:
            await client.aclose()

    mcp = MCPServer("ci-triage", instructions=INSTRUCTIONS, version="0.1.0", lifespan=lifespan)

    @mcp.tool(annotations=READ_ONLY)
    async def list_recent_runs(
        repo: Repo,
        branch: Annotated[str | None, Field(description="Only runs for this branch")] = None,
        status: Annotated[
            Literal["failure", "success", "in_progress", "completed"] | None,
            Field(description="Filter by status or conclusion"),
        ] = "failure",
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> RecentRuns:
        """List recent GitHub Actions workflow runs, newest first. Defaults to failed runs."""
        return await service.recent_runs(repo, branch, status, limit)

    @mcp.tool(annotations=READ_ONLY)
    async def get_run_failure(
        repo: Repo,
        run_id: RunId,
        include_logs: Annotated[bool, Field(description="Fetch and trim the failing jobs' logs")] = True,
    ) -> RunFailure:
        """Show a run's failed jobs and steps, with each failing job's log trimmed to the error and the lines before it."""
        return await service.run_failure(repo, run_id, include_logs)

    @mcp.tool(annotations=READ_ONLY)
    async def search_issues(
        repo: Repo,
        query: Annotated[str, Field(description="Keywords, for example from an error message")],
        state: Literal["open", "closed", "all"] = "all",
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> IssueSearch:
        """Search the repo's issues and pull requests, for example for a known flaky test or an error message."""
        return await service.search_issues(repo, query, state, limit)

    @mcp.tool(annotations=READ_ONLY)
    async def find_suspect_changes(repo: Repo, run_id: RunId) -> SuspectChanges:
        """List the commits (and their PRs) between the last successful run of the same workflow and branch and this run."""
        return await service.suspect_changes(repo, run_id)

    @mcp.tool(annotations=READ_ONLY)
    def search_runbooks(
        query: Annotated[str, Field(description="Error text, step name or symptom")],
        limit: Annotated[int, Field(ge=1, le=10)] = 3,
    ) -> RunbookSearch:
        """Search the team's markdown runbooks and quote the best-matching sections."""
        return service.search_runbooks(query, limit)

    @mcp.tool(annotations=READ_ONLY)
    async def triage_run(repo: Repo, run_id: RunId) -> TriageReport:
        """One-call triage of a failed run: failing jobs and trimmed logs, related issues, suspect commits and runbooks."""
        return await service.triage(repo, run_id)

    return mcp
