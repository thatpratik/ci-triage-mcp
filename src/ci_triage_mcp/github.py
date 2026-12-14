from __future__ import annotations

import hashlib
import json
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import httpx

from .config import Settings
from .credentials import Credentials, GitHubAppCredentials, TokenCredentials
from .models import Reason
from .store import Store

ETAG_TTL_S = 24 * 3600

Sleep = Callable[[float], Awaitable[None]]


class GitHubError(Exception):
    def __init__(self, reason: Reason, detail: str, retry_after_s: int | None = None) -> None:
        super().__init__(detail)
        self.reason: Reason = reason
        self.detail = detail
        self.retry_after_s = retry_after_s


def _rate_limit_wait(response: httpx.Response, now: float) -> int | None:
    retry_after = response.headers.get("retry-after")
    if retry_after and retry_after.isdigit():
        return int(retry_after)
    if response.headers.get("x-ratelimit-remaining") == "0":
        reset = response.headers.get("x-ratelimit-reset")
        if reset and reset.isdigit():
            return max(0, int(reset) - int(now))
        return 60
    if response.status_code == 429:
        return 60
    return None


def classify(response: httpx.Response, now: float | None = None) -> GitHubError:
    status = response.status_code
    message = ""
    try:
        body = response.json()
        if isinstance(body, dict):
            message = str(body.get("message", ""))
    except ValueError:
        message = response.text[:200]
    wait = _rate_limit_wait(response, now if now is not None else time.time())
    if status == 429 or (status == 403 and (wait is not None or "rate limit" in message.lower())):
        return GitHubError("rate_limited", f"GitHub rate limit: {message or status}", wait if wait is not None else 60)
    if status == 401:
        return GitHubError("unauthorized", f"GitHub rejected the token: {message or status}")
    if status == 403:
        return GitHubError("forbidden", f"GitHub denied access: {message or status}")
    if status == 404:
        return GitHubError("not_found", f"GitHub returned 404: {message or 'not found'}")
    if status == 410:
        return GitHubError("logs_expired", f"GitHub returned 410: {message or 'gone'}")
    if status == 422:
        return GitHubError("invalid_input", f"GitHub rejected the request: {message or status}")
    return GitHubError("upstream_error", f"GitHub returned {status}: {message}".strip())


def default_credentials(settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> Credentials:
    if settings.github_app_id and settings.github_app_private_key:
        return GitHubAppCredentials(
            settings.github_app_id, settings.github_app_private_key, settings.github_api_url, transport=transport
        )
    return TokenCredentials(settings.github_token)


class GitHubClient:
    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = anyio.sleep,
        cache: Store | None = None,
        credentials: Credentials | None = None,
    ) -> None:
        self._settings = settings
        self._sleep = sleep
        self._cache = cache
        self.credentials = credentials or default_credentials(settings, transport)
        self.cache_hits = 0
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ci-triage-mcp",
        }
        self._http = httpx.AsyncClient(
            base_url=settings.github_api_url + "/",
            headers=headers,
            timeout=httpx.Timeout(settings.github_timeout_s),
            transport=transport,
            follow_redirects=True,
        )

    @property
    def has_token(self) -> bool:
        return self.credentials.kind != "token" or bool(getattr(self.credentials, "token", None))

    async def aclose(self) -> None:
        await self._http.aclose()
        await self.credentials.aclose()

    async def _auth_headers(self, method: str, url: str, params: dict[str, Any] | None) -> dict[str, str]:
        value = await self.credentials.authorization(method, url, params)
        return {"Authorization": value} if value else {}

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        headers = {**(kwargs.pop("headers", None) or {}), **await self._auth_headers(method, url, kwargs.get("params"))}
        for attempt in range(2):
            try:
                response = await self._http.request(method, url, headers=headers, **kwargs)
            except httpx.TimeoutException as exc:
                raise GitHubError("timeout", f"GitHub did not answer in time ({type(exc).__name__})") from exc
            except httpx.TransportError as exc:
                raise GitHubError("upstream_error", f"Could not reach GitHub ({type(exc).__name__})") from exc
            if response.is_success or response.status_code == 304:
                return response
            error = classify(response)
            wait = error.retry_after_s
            if (
                error.reason == "rate_limited"
                and attempt == 0
                and wait is not None
                and wait <= self._settings.max_rate_limit_wait_s
            ):
                await self._sleep(max(wait, 1))
                continue
            raise error
        raise GitHubError("upstream_error", "unreachable retry state")

    async def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if self._cache is None:
            return (await self._send("GET", path, params=params)).json()
        scope = self.credentials.cache_scope("GET", path, params)
        identity = json.dumps([self._settings.github_api_url, scope, path, sorted((params or {}).items())], default=str)
        key = "etag:" + hashlib.sha256(identity.encode()).hexdigest()[:32]
        cached = await self._cache.get(key)
        headers = {"If-None-Match": cached["etag"]} if cached else None
        response = await self._send("GET", path, params=params, headers=headers)
        if response.status_code == 304 and cached:
            self.cache_hits += 1
            return cached["body"]
        body = response.json()
        etag = response.headers.get("etag")
        if etag:
            await self._cache.put(key, {"etag": etag, "body": body}, ETAG_TTL_S)
        return body

    async def list_runs(self, repo: str, **params: Any) -> list[dict[str, Any]]:
        clean = {k: v for k, v in params.items() if v is not None}
        data = await self.get_json(f"/repos/{repo}/actions/runs", clean)
        return list(data.get("workflow_runs", []))

    async def get_run(self, repo: str, run_id: int) -> dict[str, Any]:
        return await self.get_json(f"/repos/{repo}/actions/runs/{run_id}")

    async def list_jobs(self, repo: str, run_id: int) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = []
        page = 1
        while page <= 10:
            data = await self.get_json(
                f"/repos/{repo}/actions/runs/{run_id}/jobs",
                {"filter": "latest", "per_page": 100, "page": page},
            )
            batch = list(data.get("jobs", []))
            jobs.extend(batch)
            if len(jobs) >= int(data.get("total_count", 0)) or len(batch) < 100:
                break
            page += 1
        return jobs

    async def job_log_tail(self, repo: str, job_id: int) -> tuple[list[str], int, bool, int | None]:
        max_bytes = self._settings.max_log_bytes
        try:
            with anyio.fail_after(self._settings.log_timeout_s):
                log_path = f"/repos/{repo}/actions/jobs/{job_id}/logs"
                auth = await self._auth_headers("GET", log_path, None)
                async with self._http.stream("GET", log_path, headers=auth) as response:
                    if not response.is_success:
                        await response.aread()
                        raise classify(response)
                    length = response.headers.get("content-length")
                    total_bytes = int(length) if length and length.isdigit() else None
                    if total_bytes is None or total_bytes <= max_bytes:
                        lines, total, truncated = await self._keep_tail(response, max_bytes)
                        return lines, total, truncated, total_bytes
                    final_url = response.url
                request = self._http.build_request(
                    "GET", final_url, headers={"Range": f"bytes={total_bytes - max_bytes}-"}
                )
                if final_url.host == self._http.base_url.host:
                    request.headers.update(auth)
                response = await self._http.send(request, stream=True)
                try:
                    if response.status_code not in (200, 206):
                        await response.aread()
                        raise classify(response)
                    lines, total, _ = await self._keep_tail(response, max_bytes)
                finally:
                    await response.aclose()
                if response.status_code == 200:
                    return lines, total, True, total_bytes
                return lines[1:], len(lines) - 1, True, total_bytes
        except TimeoutError as exc:
            raise GitHubError("timeout", f"Log download exceeded {self._settings.log_timeout_s:.0f}s") from exc
        except httpx.TimeoutException as exc:
            raise GitHubError("timeout", f"Log download timed out ({type(exc).__name__})") from exc
        except httpx.TransportError as exc:
            raise GitHubError("upstream_error", f"Log download failed ({type(exc).__name__})") from exc

    @staticmethod
    async def _keep_tail(response: httpx.Response, max_bytes: int) -> tuple[list[str], int, bool]:
        tail: deque[str] = deque()
        kept = 0
        total = 0
        truncated = False
        async for line in response.aiter_lines():
            total += 1
            tail.append(line)
            kept += len(line) + 1
            while kept > max_bytes and tail:
                kept -= len(tail.popleft()) + 1
                truncated = True
        return list(tail), total, truncated

    async def search_issues(self, query: str, per_page: int) -> dict[str, Any]:
        return await self.get_json("/search/issues", {"q": query, "per_page": per_page})

    async def compare(self, repo: str, base: str, head: str) -> dict[str, Any]:
        return await self.get_json(f"/repos/{repo}/compare/{base}...{head}", {"per_page": 100})

    async def pulls_for_commit(self, repo: str, sha: str) -> list[dict[str, Any]]:
        data = await self.get_json(f"/repos/{repo}/commits/{sha}/pulls")
        return list(data) if isinstance(data, list) else []

    async def post_json(self, path: str, body: dict[str, Any] | None = None) -> Any:
        response = await self._send("POST", path, json=body or {})
        return response.json() if response.content else None

    async def rerun_failed_jobs(self, repo: str, run_id: int) -> None:
        await self.post_json(f"/repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs")

    async def create_issue(self, repo: str, title: str, body: str, labels: list[str]) -> dict[str, Any]:
        return await self.post_json(f"/repos/{repo}/issues", {"title": title, "body": body, "labels": labels})

    async def comment_issue(self, repo: str, number: int, body: str) -> dict[str, Any]:
        return await self.post_json(f"/repos/{repo}/issues/{number}/comments", {"body": body})

    async def issue_comments(self, repo: str, number: int) -> list[dict[str, Any]]:
        data = await self.get_json(f"/repos/{repo}/issues/{number}/comments", {"per_page": 100})
        return list(data) if isinstance(data, list) else []
