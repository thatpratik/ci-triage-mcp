from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio

from .config import Settings
from .github import GitHubClient, GitHubError
from .models import Source, Unavailable, WriteResult
from .service import REPO

ISSUE_LABELS = ["ci-triage"]


def signature_key(error_signature: str) -> str:
    normalised = re.sub(r"\s+", " ", error_signature.strip().lower())
    return "citriage" + hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:12]


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = anyio.Lock()

    def _read(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def get(self, key: str) -> dict[str, Any] | None:
        return self._read().get(key)

    def put(self, key: str, value: dict[str, Any]) -> None:
        data = self._read()
        data[key] = {**value, "at": int(time.time())}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self.path)


class WriteService:
    def __init__(
        self,
        settings: Settings,
        github: GitHubClient,
        scopes: Callable[[], frozenset[str]],
        client_id: Callable[[], str],
    ) -> None:
        self.settings = settings
        self.github = github
        self.scopes = scopes
        self.client_id = client_id
        self.ledger = Ledger(settings.state_dir / "writes.json")

    def _refuse(self, action: str, repo: str, source: Source, scope: str) -> WriteResult | None:
        reason: str | None = None
        kind = "invalid_input"
        if not REPO.match(repo):
            reason = f"repo must look like owner/name, got {repo!r}"
        elif not self.settings.allowed_repos:
            kind, reason = "repo_not_allowed", "CI_TRIAGE_REPOS is empty, so no repo is allowed; list repos or owner/* patterns"
        elif not self.settings.repo_allowed(repo):
            kind, reason = "repo_not_allowed", f"{repo} is not in CI_TRIAGE_REPOS"
        elif source in self.settings.disabled_sources:
            kind, reason = "disabled", f"{source} is switched off (CI_TRIAGE_DISABLED_SOURCES)"
        elif scope not in self.scopes():
            kind, reason = "missing_scope", f"this needs the {scope} scope"
        if reason is None:
            return None
        return WriteResult(
            action=action,
            outcome="refused",
            repo=repo,
            idempotency_key=None,
            detail=reason,
            unavailable=[Unavailable(source=source, reason=kind, detail=reason)],
        )

    @staticmethod
    def _failed(action: str, repo: str, source: Source, key: str | None, error: GitHubError, **extra: Any) -> WriteResult:
        return WriteResult(
            action=action,
            outcome="failed",
            repo=repo,
            idempotency_key=key,
            detail=error.detail,
            unavailable=[Unavailable(source=source, reason=error.reason, detail=error.detail, retry_after_s=error.retry_after_s)],
            **extra,
        )

    async def rerun_failed_jobs(self, repo: str, run_id: int) -> WriteResult:
        action = "rerun_failed_jobs"
        if refusal := self._refuse(action, repo, "github_actions", "ci:rerun"):
            return refusal
        async with self.ledger.lock:
            try:
                run = await self.github.get_run(repo, run_id)
            except GitHubError as error:
                return self._failed(action, repo, "github_actions", None, error, run_id=run_id)
            attempt = int(run.get("run_attempt") or 1)
            key = f"rerun:{repo.lower()}:{run_id}:{attempt}"
            url = run.get("html_url")
            common = dict(action=action, repo=repo, idempotency_key=key, run_id=run_id, url=url, unavailable=[])
            if run.get("status") != "completed":
                return WriteResult(outcome="run_in_progress", detail=f"attempt {attempt} is {run.get('status')}; nothing to re-run yet", **common)
            if run.get("conclusion") not in ("failure", "timed_out", "cancelled", "startup_failure"):
                return WriteResult(outcome="run_not_failed", detail=f"attempt {attempt} concluded {run.get('conclusion')}", **common)
            if previous := self.ledger.get(key):
                return WriteResult(
                    outcome="already_requested",
                    detail=f"failed jobs of attempt {attempt} were already re-run by {previous.get('by')}",
                    **common,
                )
            try:
                await self.github.rerun_failed_jobs(repo, run_id)
            except GitHubError as error:
                return self._failed(action, repo, "github_actions", key, error, run_id=run_id, url=url)
            self.ledger.put(key, {"by": self.client_id()})
            return WriteResult(outcome="rerun_requested", detail=f"re-running the failed jobs of attempt {attempt}", **common)

    async def _find_issue(self, repo: str, marker: str) -> dict[str, Any] | None:
        data = await self.github.search_issues(f"repo:{repo} {marker} in:body is:issue is:open", 5)
        for item in data.get("items", []):
            if marker in (item.get("body") or ""):
                return item
        return None

    async def open_or_comment_issue(
        self, repo: str, error_signature: str, title: str, body: str, run_id: int | None
    ) -> WriteResult:
        action = "open_or_comment_issue"
        if refusal := self._refuse(action, repo, "github_issues", "issues:write"):
            return refusal
        if not error_signature.strip() or not title.strip():
            return WriteResult(
                action=action,
                outcome="refused",
                repo=repo,
                idempotency_key=None,
                detail="error_signature and title are required",
                unavailable=[Unavailable(source="github_issues", reason="invalid_input", detail="error_signature and title are required")],
            )
        marker = signature_key(error_signature)
        run_marker = f"{marker}-run-{run_id}" if run_id is not None else f"{marker}-note-{hashlib.sha256(body.encode()).hexdigest()[:8]}"
        issue_key = f"issue:{repo.lower()}:{marker}"
        comment_key = f"comment:{repo.lower()}:{run_marker}"
        footer = f"\n\n---\nci-triage signature `{marker}`" + (f", run {run_id}" if run_id is not None else "")
        async with self.ledger.lock:
            try:
                known = self.ledger.get(issue_key)
                number = known.get("number") if known else None
                url = known.get("url") if known else None
                if number is None:
                    found = await self._find_issue(repo, marker)
                    if found is not None:
                        number, url = int(found["number"]), found.get("html_url")
                        self.ledger.put(issue_key, {"number": number, "url": url, "by": "search"})
                if number is None:
                    created = await self.github.create_issue(repo, title.strip(), body.strip() + footer, ISSUE_LABELS)
                    number, url = int(created["number"]), created.get("html_url")
                    self.ledger.put(issue_key, {"number": number, "url": url, "by": self.client_id()})
                    self.ledger.put(comment_key, {"number": number, "by": self.client_id()})
                    return WriteResult(
                        action=action, outcome="issue_opened", repo=repo, idempotency_key=issue_key,
                        run_id=run_id, issue_number=number, url=url, detail=f"opened #{number}", unavailable=[],
                    )
                common = dict(action=action, repo=repo, idempotency_key=comment_key, run_id=run_id, issue_number=number, url=url, unavailable=[])
                if self.ledger.get(comment_key):
                    return WriteResult(outcome="already_commented", detail=f"#{number} already has a note for this", **common)
                comments = await self.github.issue_comments(repo, number)
                if any(run_marker in (c.get("body") or "") for c in comments):
                    self.ledger.put(comment_key, {"number": number, "by": "comments"})
                    return WriteResult(outcome="already_commented", detail=f"#{number} already has a note for this", **common)
                await self.github.comment_issue(repo, number, body.strip() + f"\n\n---\nci-triage `{run_marker}`")
                self.ledger.put(comment_key, {"number": number, "by": self.client_id()})
                return WriteResult(outcome="commented", detail=f"added a note to #{number}", **common)
            except GitHubError as error:
                return self._failed(action, repo, "github_issues", issue_key, error, run_id=run_id)
