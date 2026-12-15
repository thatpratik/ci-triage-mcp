from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .audit import audited, configure_audit_log
from .auth import StaticTokenVerifier, current_client, current_repo_patterns, current_scopes
from .config import Settings
from .github import GitHubClient
from .models import IssueSearch, RecentRuns, RunbookSearch, RunFailure, SuspectChanges, TriageReport, WriteResult
from .service import TriageService
from .store import Store, build_store
from .writes import WriteService

INSTRUCTIONS = """\
Tools for triaging failing GitHub Actions builds. Start with triage_run when you have a run id, or
list_recent_runs to find one. Every result has an `unavailable` list: when a source failed (rate limit,
expired logs, missing token, timeout) the rest of the result is still valid, and you should say which
source was missing instead of guessing what it would have shown. The two write tools (rerun_failed_jobs,
open_or_comment_issue) need their own scopes, only touch repos on the server's allow-list, and are safe to
retry: a repeated call returns the earlier outcome instead of acting twice."""

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

Repo = Annotated[str, Field(description="GitHub repository as owner/name")]
RunId = Annotated[int, Field(description="GitHub Actions workflow run id")]


def build_server(
    settings: Settings, github: GitHubClient | None = None, http: bool = False, store: Store | None = None
) -> MCPServer:
    store = store or build_store(settings.store_kind, settings.state_dir, settings.redis_url)
    client = github or GitHubClient(settings, cache=store if settings.etag_cache else None)
    scopes = lambda: current_scopes(settings)
    service = TriageService(settings, client, scopes, current_repo_patterns)
    writes = WriteService(
        settings, client, scopes, current_client, store, current_repo_patterns, run_signature=service.run_signature
    )
    auth_kwargs: dict = {}
    if http:
        if settings.tokens_file is None:
            raise ValueError("HTTP mode needs CI_TRIAGE_TOKENS_FILE; mint tokens with scripts/mint_token.py")
        auth_kwargs = dict(
            token_verifier=StaticTokenVerifier(settings.tokens_file, settings.resource_url),
            auth=AuthSettings(
                issuer_url=settings.issuer_url or settings.resource_url.rsplit("/", 1)[0],
                resource_server_url=settings.resource_url,
                required_scopes=[],
                validate_token_resource=True,
            ),
        )

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        try:
            yield None
        finally:
            await client.aclose()
            await store.aclose()

    mcp = MCPServer("ci-triage", instructions=INSTRUCTIONS, version="0.2.0", lifespan=lifespan, **auth_kwargs)
    configure_audit_log(settings.audit_log)

    def tool(annotations: ToolAnnotations) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            wrapped = audited(fn.__name__, fn, current_client, scopes)
            mcp.tool(annotations=annotations)(wrapped)
            return wrapped

        return register

    @tool(READ_ONLY)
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

    @tool(READ_ONLY)
    async def get_run_failure(
        repo: Repo,
        run_id: RunId,
        include_logs: Annotated[bool, Field(description="Fetch and trim the failing jobs' logs")] = True,
        excerpt_chars: Annotated[
            int,
            Field(
                ge=500,
                le=12000,
                description="Longest log excerpt per job, in characters; all excerpts together are kept under 9,000",
            ),
        ] = 3000,
    ) -> RunFailure:
        """Show a run's failed jobs and steps, with each failing job's log trimmed to the error and the lines before it."""
        return await service.run_failure(repo, run_id, include_logs, excerpt_chars)

    @tool(READ_ONLY)
    async def search_issues(
        repo: Repo,
        query: Annotated[str, Field(description="Keywords, for example from an error message")],
        state: Literal["open", "closed", "all"] = "all",
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> IssueSearch:
        """Search the repo's issues and pull requests, for example for a known flaky test or an error message."""
        return await service.search_issues(repo, query, state, limit)

    @tool(READ_ONLY)
    async def find_suspect_changes(repo: Repo, run_id: RunId) -> SuspectChanges:
        """List the commits (and their PRs) between the last successful run of the same workflow and branch and this run."""
        return await service.suspect_changes(repo, run_id)

    @tool(READ_ONLY)
    def search_runbooks(
        query: Annotated[str, Field(description="Error text, step name or symptom")],
        limit: Annotated[int, Field(ge=1, le=10)] = 3,
    ) -> RunbookSearch:
        """Search the team's markdown runbooks and quote the best-matching sections."""
        return service.search_runbooks(query, limit)

    @tool(READ_ONLY)
    async def triage_run(repo: Repo, run_id: RunId) -> TriageReport:
        """One-call triage of a failed run: failure groups with one example log each, related issues, suspect
        commits and runbooks. Use get_run_failure for every failed job or longer logs."""
        return await service.triage(repo, run_id)

    @tool(WRITE)
    async def rerun_failed_jobs(repo: Repo, run_id: RunId) -> WriteResult:
        """Re-run only the failed jobs of a completed, failed run. Needs the ci:rerun scope. Calling it again for the
        same run attempt does nothing and reports the earlier request."""
        return await writes.rerun_failed_jobs(repo, run_id)

    @tool(WRITE)
    async def open_or_comment_issue(
        repo: Repo,
        run_id: RunId,
        title: Annotated[str, Field(description="Issue title, used only when a new issue is opened")],
        body: Annotated[str, Field(description="Markdown: what failed, the evidence, and the suspected cause")],
    ) -> WriteResult:
        """Open an issue for a failed run, or add a note to the open issue that already tracks the same failure.
        The server works out the failure's error signature from the run itself, so calling this again for the
        same run, or for another run with the same error, does not open a second issue. Needs issues:write."""
        return await writes.open_or_comment_issue(repo, run_id, title, body)

    return mcp
