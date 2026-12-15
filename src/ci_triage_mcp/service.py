from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any, Literal, TypeVar

import anyio

from .config import Settings, repo_matches
from .github import GitHubClient, GitHubError
from .logs import error_signature, shorten, trim_log
from .models import (
    CommitInfo,
    FailedJob,
    FailedStep,
    FailureGroup,
    IssueHit,
    IssueSearch,
    LogExcerpt,
    RecentRuns,
    RunbookHit,
    RunbookSearch,
    RunFailure,
    RunSummary,
    Source,
    SuspectChanges,
    TriageReport,
    Unavailable,
)
from .runbooks import GENERIC, RunbookIndex, tokenize

REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*/[A-Za-z0-9_.\-]+$")
FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "startup_failure", "action_required"})
MAX_LOG_JOBS = 6
MAX_JOBS_SHOWN = 20
TRIAGE_EXCERPT_CHARS = 1500
DEFAULT_EXCERPT_CHARS = 3000
MAX_EXCERPT_CHARS = 12000
TOTAL_EXCERPT_CHARS = 9000
MAX_PR_LOOKUPS = 10

T = TypeVar("T")


def run_summary(run: dict[str, Any]) -> RunSummary:
    head_commit = run.get("head_commit") or {}
    message = head_commit.get("message") or ""
    return RunSummary(
        id=int(run["id"]),
        name=run.get("name"),
        workflow_id=run.get("workflow_id"),
        branch=run.get("head_branch"),
        event=run.get("event"),
        status=run.get("status"),
        conclusion=run.get("conclusion"),
        head_sha=run.get("head_sha", ""),
        commit_title=message.splitlines()[0] if message else None,
        run_attempt=run.get("run_attempt"),
        created_at=run.get("created_at"),
        url=run.get("html_url"),
    )


def failed_job(job: dict[str, Any]) -> FailedJob:
    steps = [
        FailedStep(number=int(s.get("number", 0)), name=s.get("name", ""), conclusion=s.get("conclusion"))
        for s in job.get("steps") or []
        if s.get("conclusion") in FAILED_CONCLUSIONS
    ]
    return FailedJob(
        id=int(job["id"]),
        name=job.get("name", ""),
        conclusion=job.get("conclusion"),
        failed_steps=steps,
        url=job.get("html_url"),
    )


def group_failures(by_step: dict[str, list[FailedJob]]) -> list[FailureGroup]:
    groups: list[FailureGroup] = []
    for step, members in by_step.items():
        by_signature: dict[str | None, list[FailedJob]] = {}
        for job in members:
            signature = error_signature(job.log.error_lines) if job.log else None
            by_signature.setdefault(signature, []).append(job)
        known = [sig for sig in by_signature if sig is not None]
        if len(known) == 1 and None in by_signature:
            by_signature[known[0]] = by_signature[known[0]] + by_signature.pop(None)
        for signature, group in by_signature.items():
            groups.append(
                FailureGroup(
                    step=step,
                    error_signature=signature,
                    job_count=len(group),
                    logs_read=sum(1 for j in group if j.log is not None),
                    jobs=[j.name for j in group[:10]],
                    example_job_id=next((j.id for j in group if j.log is not None), group[0].id),
                )
            )
    groups.sort(key=lambda g: (g.job_count, g.logs_read), reverse=True)
    return groups


def search_terms(text: str, max_terms: int = 4) -> str:
    seen: list[str] = []
    for token in tokenize(text):
        if len(token) < 3 or token.isdigit() or token in seen or token in GENERIC:
            continue
        seen.append(token)
        if len(seen) == max_terms:
            break
    return " ".join(seen)


class TriageService:
    def __init__(
        self,
        settings: Settings,
        github: GitHubClient,
        scopes: Callable[[], frozenset[str]] | None = None,
        caller_repos: Callable[[], frozenset[str] | None] | None = None,
    ) -> None:
        self.settings = settings
        self.github = github
        self.scopes = scopes or (lambda: settings.stdio_scopes)
        self.caller_repos = caller_repos or (lambda: None)

    def source_gate(self, source: Source, scope: str | None = None) -> Unavailable | None:
        if source in self.settings.disabled_sources:
            return Unavailable(source=source, reason="disabled", detail=f"{source} is switched off (CI_TRIAGE_DISABLED_SOURCES)")
        if scope is not None and scope not in self.scopes():
            return Unavailable(source=source, reason="missing_scope", detail=f"this needs the {scope} scope")
        return None

    def _gate(self, repo: str, source: Source, scope: str | None = None) -> Unavailable | None:
        if not REPO.match(repo):
            return Unavailable(source=source, reason="invalid_input", detail=f"repo must look like owner/name, got {repo!r}")
        if not self.settings.repo_allowed(repo):
            return Unavailable(
                source=source,
                reason="repo_not_allowed",
                detail=f"{repo} is not in CI_TRIAGE_REPOS"
                if self.settings.allowed_repos
                else "CI_TRIAGE_REPOS is empty, so no repo is allowed; list repos or owner/* patterns",
            )
        patterns = self.caller_repos()
        if patterns is not None and not repo_matches(repo, patterns):
            return Unavailable(source=source, reason="repo_not_allowed", detail=f"this caller's token does not cover {repo}")
        return self.source_gate(source, scope)

    @staticmethod
    def _unavailable(source: Source, error: GitHubError) -> Unavailable:
        return Unavailable(source=source, reason=error.reason, detail=error.detail, retry_after_s=error.retry_after_s)

    async def _guard(
        self, source: Source, timeout_s: float, call: Callable[[], Awaitable[T]], unavailable: list[Unavailable]
    ) -> T | None:
        try:
            with anyio.fail_after(timeout_s):
                return await call()
        except GitHubError as error:
            unavailable.append(self._unavailable(source, error))
        except TimeoutError:
            unavailable.append(
                Unavailable(source=source, reason="timeout", detail=f"{source} gave no answer within {timeout_s:.0f}s")
            )
        return None

    async def recent_runs(
        self, repo: str, branch: str | None, status: str | None, limit: int
    ) -> RecentRuns:
        unavailable: list[Unavailable] = []
        if gate := self._gate(repo, "github_actions", "ci:read"):
            return RecentRuns(repo=repo, runs=[], unavailable=[gate])
        runs = await self._guard(
            "github_actions",
            self.settings.github_timeout_s * 2,
            lambda: self.github.list_runs(repo, branch=branch, status=status, per_page=max(1, min(limit, 50))),
            unavailable,
        )
        return RecentRuns(repo=repo, runs=[run_summary(r) for r in (runs or [])][:limit], unavailable=unavailable)

    async def _job_log(self, repo: str, job: FailedJob) -> LogExcerpt:
        try:
            lines, total, truncated, total_bytes = await self.github.job_log_tail(repo, job.id)
        except GitHubError as error:
            detail = f"log for job {job.id} ({job.name}): {error.detail}"
            if error.reason in ("logs_expired", "not_found"):
                detail += "; job logs are only kept for the repo's retention period"
            if error.reason == "forbidden" and not self.github.has_token:
                detail += "; downloading job logs needs a GITHUB_TOKEN, even for public repos"
            raise GitHubError(error.reason, detail, error.retry_after_s) from error
        return trim_log(lines, total_lines=total, already_truncated=truncated, total_bytes=total_bytes)

    async def run_failure(
        self, repo: str, run_id: int, include_logs: bool = True, excerpt_chars: int | None = None
    ) -> RunFailure:
        unavailable: list[Unavailable] = []
        if gate := self._gate(repo, "github_actions", "ci:read"):
            return RunFailure(repo=repo, run=None, failed_jobs=[], unavailable=[gate])
        timeout = self.settings.github_timeout_s * 2
        run_data = await self._guard("github_actions", timeout, lambda: self.github.get_run(repo, run_id), unavailable)
        jobs_data = await self._guard("github_actions", timeout, lambda: self.github.list_jobs(repo, run_id), unavailable)
        run = run_summary(run_data) if run_data else None
        jobs = [failed_job(j) for j in (jobs_data or []) if j.get("conclusion") in FAILED_CONCLUSIONS]
        by_step: dict[str, list[FailedJob]] = {}
        for job in jobs:
            step = job.failed_steps[0].name if job.failed_steps else "(no failed step reported)"
            by_step.setdefault(step, []).append(job)
        sampled: list[FailedJob] = []
        if include_logs and jobs:
            queues = [list(group) for group in sorted(by_step.values(), key=len, reverse=True)]
            while len(sampled) < MAX_LOG_JOBS and any(queues):
                for queue in queues:
                    if queue and len(sampled) < MAX_LOG_JOBS:
                        sampled.append(queue.pop(0))
            results: dict[int, LogExcerpt | None] = {}

            async def fetch(job: FailedJob) -> None:
                results[job.id] = await self._guard(
                    "github_actions", self.settings.log_timeout_s + 5, lambda: self._job_log(repo, job), unavailable
                )

            async with anyio.create_task_group() as tg:
                for job in sampled:
                    tg.start_soon(fetch, job)
            for job in sampled:
                job.log = results.get(job.id)
            if len(jobs) > len(sampled):
                unavailable.append(
                    Unavailable(
                        source="github_actions",
                        reason="partial",
                        detail=f"logs read for {len(sampled)} of {len(jobs)} failed jobs, spread across {len(by_step)} failing steps",
                    )
                )
        groups = group_failures(by_step)
        if excerpt_chars is not None:
            logged = [job for job in jobs if job.log is not None]
            limit = max(500, min(excerpt_chars, MAX_EXCERPT_CHARS, TOTAL_EXCERPT_CHARS // max(1, len(logged))))
            for job in logged:
                job.log = shorten(job.log, limit)
        shown = [j for j in jobs if j.log is not None] + [j for j in jobs if j.log is None]
        return RunFailure(
            repo=repo,
            run=run,
            failed_job_count=len(jobs),
            failure_groups=groups,
            failed_jobs=shown[:MAX_JOBS_SHOWN],
            unavailable=unavailable,
        )

    async def run_signature(self, repo: str, run_id: int) -> tuple[str | None, RunFailure]:
        failure = await self.run_failure(repo, run_id)
        signature = next((g.error_signature for g in failure.failure_groups if g.error_signature), None)
        if signature is None and failure.failure_groups:
            group = failure.failure_groups[0]
            workflow = failure.run.name if failure.run else "workflow"
            signature = f"{workflow}: {group.step} failed"
        return signature, failure

    async def search_issues(
        self, repo: str, query: str, state: Literal["open", "closed", "all"], limit: int
    ) -> IssueSearch:
        unavailable: list[Unavailable] = []
        if gate := self._gate(repo, "github_issues", "issues:read"):
            return IssueSearch(repo=repo, query=query, total_count=0, results=[], unavailable=[gate])
        cleaned = re.sub(r"\s+", " ", re.sub(r"[\"\\:<>]", " ", query)).strip()
        if not cleaned:
            return IssueSearch(
                repo=repo,
                query=query,
                total_count=0,
                results=[],
                unavailable=[Unavailable(source="github_issues", reason="invalid_input", detail="query is empty")],
            )
        q = f"repo:{repo} {cleaned[:200]}"
        if state != "all":
            q += f" state:{state}"
        per_kind: dict[str, Any] = {}

        async def search(kind: str) -> None:
            per_kind[kind] = await self._guard(
                "github_issues",
                self.settings.github_timeout_s * 2,
                lambda: self.github.search_issues(f"{q} is:{kind}", max(1, min(limit, 50))),
                unavailable,
            )

        async with anyio.create_task_group() as tg:
            tg.start_soon(search, "issue")
            tg.start_soon(search, "pull-request")
        found = [d for d in (per_kind.get("issue"), per_kind.get("pull-request")) if d]
        data: dict[str, Any] | None = None
        if found:
            items = sorted(
                (item for d in found for item in d.get("items", [])),
                key=lambda item: item.get("updated_at") or "",
                reverse=True,
            )
            data = {
                "total_count": sum(int(d.get("total_count", 0)) for d in found),
                "incomplete_results": any(d.get("incomplete_results") for d in found),
                "items": items,
            }
        hits = [
            IssueHit(
                number=int(item["number"]),
                title=item.get("title", ""),
                state=item.get("state", ""),
                is_pull_request="pull_request" in item,
                labels=[label.get("name", "") for label in item.get("labels") or []],
                updated_at=item.get("updated_at"),
                url=item.get("html_url", ""),
            )
            for item in (data or {}).get("items", [])
        ][:limit]
        if data and data.get("incomplete_results"):
            unavailable.append(
                Unavailable(source="github_issues", reason="partial", detail="GitHub search returned incomplete results")
            )
        return IssueSearch(
            repo=repo,
            query=q,
            total_count=int((data or {}).get("total_count", 0)),
            results=hits,
            unavailable=_dedupe(unavailable),
        )

    async def suspect_changes(self, repo: str, run_id: int, run_data: dict[str, Any] | None = None) -> SuspectChanges:
        unavailable: list[Unavailable] = []
        empty = dict(repo=repo, failing_sha=None, last_good_sha=None, last_good_run_id=None, commits=[], truncated=False)
        if gate := self._gate(repo, "github_actions", "ci:read"):
            return SuspectChanges(**empty, unavailable=[gate])
        timeout = self.settings.github_timeout_s * 2
        if run_data is None:
            run_data = await self._guard("github_actions", timeout, lambda: self.github.get_run(repo, run_id), unavailable)
        if not run_data:
            return SuspectChanges(**empty, unavailable=unavailable)
        failing_sha = run_data.get("head_sha")
        workflow_id = run_data.get("workflow_id")
        branch = run_data.get("head_branch")
        created = run_data.get("created_at") or ""

        async def successes(on: str) -> list[dict[str, Any]] | None:
            data = await self._guard(
                "github_actions",
                timeout,
                lambda: self.github.get_json(
                    f"/repos/{repo}/actions/workflows/{workflow_id}/runs",
                    {"branch": on, "status": "success", "per_page": 20, **({"created": f"<{created}"} if created else {})},
                ),
                unavailable,
            )
            if data is None:
                return None
            return [
                r
                for r in data.get("workflow_runs", [])
                if (r.get("created_at") or "") < created and r.get("head_sha") != failing_sha
            ]

        baseline_branch = branch
        default_branch: str | None = None
        previous = await successes(branch)
        if previous == []:
            repo_data = await self._guard(
                "github_actions", timeout, lambda: self.github.get_json(f"/repos/{repo}"), unavailable
            )
            default_branch = (repo_data or {}).get("default_branch")
            if default_branch and default_branch != branch:
                baseline_branch = default_branch
                previous = await successes(default_branch)
        if not previous:
            if previous is not None:
                tried = branch if baseline_branch == branch else f"{branch} or {default_branch}"
                unavailable.append(
                    Unavailable(
                        source="github_actions",
                        reason="not_found",
                        detail=f"no earlier successful run of this workflow on {tried} before this run",
                    )
                )
            return SuspectChanges(**{**empty, "failing_sha": failing_sha}, unavailable=unavailable)
        last_good = previous[0]
        last_good_sha = last_good.get("head_sha")
        comparison = await self._guard(
            "github_actions", timeout, lambda: self.github.compare(repo, last_good_sha, failing_sha), unavailable
        )
        raw_commits = (comparison or {}).get("commits", [])
        commits = [
            CommitInfo(
                sha=c["sha"],
                title=((c.get("commit") or {}).get("message") or "").splitlines()[0] if (c.get("commit") or {}).get("message") else "",
                author=((c.get("author") or {}).get("login")) or ((c.get("commit") or {}).get("author") or {}).get("name"),
                url=c.get("html_url"),
            )
            for c in reversed(raw_commits)
        ]
        pr_errors: list[Unavailable] = []

        async def attach_prs(commit: CommitInfo) -> None:
            pulls = await self._guard(
                "github_issues", timeout, lambda: self.github.pulls_for_commit(repo, commit.sha), pr_errors
            )
            commit.pull_requests = [int(p["number"]) for p in pulls or []]

        if pr_gate := self.source_gate("github_issues", "issues:read"):
            pr_errors.append(pr_gate)
        else:
            async with anyio.create_task_group() as tg:
                for commit in commits[:MAX_PR_LOOKUPS]:
                    tg.start_soon(attach_prs, commit)
        if pr_errors:
            unavailable.append(pr_errors[0])
        total = int((comparison or {}).get("total_commits", len(raw_commits)))
        return SuspectChanges(
            repo=repo,
            failing_sha=failing_sha,
            baseline_branch=baseline_branch,
            last_good_sha=last_good_sha,
            last_good_run_id=last_good.get("id"),
            commits=commits,
            truncated=total > len(raw_commits),
            unavailable=unavailable,
        )

    def search_runbooks(self, query: str, limit: int) -> RunbookSearch:
        if gate := self.source_gate("runbooks"):
            return RunbookSearch(query=query, results=[], unavailable=[gate])
        if not self.settings.runbook_dirs:
            return RunbookSearch(
                query=query,
                results=[],
                unavailable=[
                    Unavailable(source="runbooks", reason="not_configured", detail="set CI_TRIAGE_RUNBOOK_DIRS")
                ],
            )
        index, problems = RunbookIndex.from_dirs(self.settings.runbook_dirs)
        unavailable = [Unavailable(source="runbooks", reason="not_found", detail=p) for p in problems]
        hits: list[RunbookHit] = index.search(query, limit=max(1, min(limit, 10)))
        return RunbookSearch(query=query, results=hits, unavailable=unavailable)

    async def triage(self, repo: str, run_id: int) -> TriageReport:
        failure = await self.run_failure(repo, run_id)
        unavailable = list(failure.unavailable)
        if failure.run is not None and failure.failed_job_count == 0:
            return TriageReport(
                repo=repo,
                run=failure.run,
                failed_jobs=[],
                error_signature=None,
                related_issues=[],
                suspect_commits=[],
                last_good_sha=None,
                runbooks=[],
                unavailable=unavailable,
            )
        signature = next((g.error_signature for g in failure.failure_groups if g.error_signature), None)
        step_names = " ".join(dict.fromkeys(g.step for g in failure.failure_groups if not g.step.startswith("(")))
        query_text = " ".join(filter(None, [signature, step_names])) or " ".join(j.name for j in failure.failed_jobs)

        issues: IssueSearch | None = None
        suspects: SuspectChanges | None = None

        async def run_issues() -> None:
            nonlocal issues
            terms = search_terms(signature or query_text)
            if terms:
                issues = await self.search_issues(repo, terms, "all", 5)
                fewer = " ".join(terms.split()[:2])
                if issues.total_count == 0 and not issues.unavailable and fewer != terms:
                    issues = await self.search_issues(repo, fewer, "all", 5)

        async def run_suspects() -> None:
            nonlocal suspects
            if failure.run is not None:
                suspects = await self.suspect_changes(repo, run_id)

        async with anyio.create_task_group() as tg:
            tg.start_soon(run_issues)
            tg.start_soon(run_suspects)

        runbooks = self.search_runbooks(query_text, 3) if query_text.strip() else None
        for part in (issues, suspects, runbooks):
            if part is not None:
                unavailable.extend(part.unavailable)
        if issues is None and failure.run is not None:
            unavailable.append(
                Unavailable(source="github_issues", reason="partial", detail="no error text to search issues with")
            )
        examples = {g.example_job_id for g in failure.failure_groups}
        compact = [
            job.model_copy(update={"log": shorten(job.log, TRIAGE_EXCERPT_CHARS, 5) if job.log else None})
            for job in failure.failed_jobs
            if job.id in examples
        ]
        note = None
        if failure.failed_job_count > len(compact):
            note = (
                f"showing one example job per failure group ({len(compact)} of {failure.failed_job_count} failed jobs); "
                "get_run_failure lists every failed job and takes excerpt_chars for longer logs"
            )
        return TriageReport(
            repo=repo,
            note=note,
            run=failure.run,
            failed_job_count=failure.failed_job_count,
            failure_groups=failure.failure_groups,
            failed_jobs=compact,
            error_signature=signature,
            related_issues=issues.results if issues else [],
            suspect_commits=suspects.commits if suspects else [],
            last_good_sha=suspects.last_good_sha if suspects else None,
            baseline_branch=suspects.baseline_branch if suspects else None,
            runbooks=runbooks.results if runbooks else [],
            unavailable=_dedupe(unavailable),
        )


def _dedupe(items: list[Unavailable]) -> list[Unavailable]:
    seen: set[tuple[str, str, str]] = set()
    out: list[Unavailable] = []
    for item in items:
        key = (item.source, item.reason, item.detail)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out
