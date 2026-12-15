from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Source = Literal["github_actions", "github_issues", "runbooks"]
Reason = Literal[
    "not_configured",
    "repo_not_allowed",
    "unauthorized",
    "forbidden",
    "not_found",
    "logs_expired",
    "rate_limited",
    "timeout",
    "upstream_error",
    "invalid_input",
    "partial",
    "disabled",
    "missing_scope",
]


class Unavailable(BaseModel):
    source: Source
    reason: Reason
    detail: str
    retry_after_s: int | None = None


class RunSummary(BaseModel):
    id: int
    name: str | None
    workflow_id: int | None
    branch: str | None
    event: str | None
    status: str | None
    conclusion: str | None
    head_sha: str
    commit_title: str | None
    run_attempt: int | None
    created_at: str | None
    url: str | None


class FailedStep(BaseModel):
    number: int
    name: str
    conclusion: str | None


class LogExcerpt(BaseModel):
    error_lines: list[str]
    excerpt: str
    total_lines: int
    truncated: bool
    redactions: int = 0
    total_bytes: int | None = None


class FailedJob(BaseModel):
    id: int
    name: str
    conclusion: str | None
    failed_steps: list[FailedStep]
    url: str | None
    log: LogExcerpt | None = None


class FailureGroup(BaseModel):
    step: str
    error_signature: str | None
    job_count: int
    logs_read: int
    jobs: list[str]
    example_job_id: int


class IssueHit(BaseModel):
    number: int
    title: str
    state: str
    is_pull_request: bool
    labels: list[str]
    updated_at: str | None
    url: str


class CommitInfo(BaseModel):
    sha: str
    title: str
    author: str | None
    url: str | None
    pull_requests: list[int] = Field(default_factory=list)


class RunbookHit(BaseModel):
    path: str
    heading: str
    score: float
    quote: str


class RecentRuns(BaseModel):
    repo: str
    runs: list[RunSummary]
    unavailable: list[Unavailable]


class RunFailure(BaseModel):
    repo: str
    run: RunSummary | None
    failed_job_count: int = 0
    failure_groups: list[FailureGroup] = Field(default_factory=list)
    failed_jobs: list[FailedJob]
    unavailable: list[Unavailable]


class IssueSearch(BaseModel):
    repo: str
    query: str
    total_count: int
    results: list[IssueHit]
    unavailable: list[Unavailable]


class SuspectChanges(BaseModel):
    repo: str
    failing_sha: str | None
    baseline_branch: str | None = None
    last_good_sha: str | None
    last_good_run_id: int | None
    commits: list[CommitInfo]
    truncated: bool
    unavailable: list[Unavailable]


class RunbookSearch(BaseModel):
    query: str
    results: list[RunbookHit]
    unavailable: list[Unavailable]


class TriageReport(BaseModel):
    repo: str
    note: str | None = None
    run: RunSummary | None
    failed_job_count: int = 0
    failure_groups: list[FailureGroup] = Field(default_factory=list)
    failed_jobs: list[FailedJob]
    error_signature: str | None
    related_issues: list[IssueHit]
    suspect_commits: list[CommitInfo]
    last_good_sha: str | None
    baseline_branch: str | None = None
    runbooks: list[RunbookHit]
    unavailable: list[Unavailable]


class WriteResult(BaseModel):
    action: Literal["rerun_failed_jobs", "open_or_comment_issue"]
    outcome: Literal[
        "rerun_requested",
        "already_requested",
        "run_in_progress",
        "run_not_failed",
        "issue_opened",
        "commented",
        "already_commented",
        "refused",
        "failed",
    ]
    repo: str
    idempotency_key: str | None
    run_id: int | None = None
    issue_number: int | None = None
    url: str | None = None
    detail: str
    unavailable: list[Unavailable]
