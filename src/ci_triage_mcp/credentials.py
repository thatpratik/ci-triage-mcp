from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx
import jwt

REPO_PATH = re.compile(r"/repos/([^/]+)/([^/]+)")
SEARCH_REPO = re.compile(r"\brepo:([\w.\-]+)/([\w.\-]+)")
READ_PERMISSIONS = {"actions": "read", "contents": "read", "issues": "read", "pull_requests": "read", "metadata": "read"}
REFRESH_MARGIN_S = 300


def target_repo(method: str, url: str, params: dict[str, Any] | None) -> tuple[str, str] | None:
    path = urlsplit(url).path
    if match := REPO_PATH.search(path):
        return match.group(1), match.group(2)
    query = " ".join(str(v) for v in (params or {}).values()) + " " + " ".join(
        " ".join(v) for v in parse_qs(urlsplit(url).query).values()
    )
    if match := SEARCH_REPO.search(query):
        return match.group(1), match.group(2)
    return None


def permissions_for(method: str, url: str) -> dict[str, str]:
    path = urlsplit(url).path
    permissions = dict(READ_PERMISSIONS)
    if method != "GET":
        if path.endswith("/rerun-failed-jobs") or "/actions/" in path:
            permissions["actions"] = "write"
        if "/issues" in path:
            permissions["issues"] = "write"
    return permissions


class Credentials(Protocol):
    kind: str

    async def authorization(self, method: str, url: str, params: dict[str, Any] | None) -> str | None: ...

    def cache_scope(self, method: str, url: str, params: dict[str, Any] | None) -> str: ...

    async def aclose(self) -> None: ...


class TokenCredentials:
    kind = "token"

    def __init__(self, token: str | None) -> None:
        self.token = token
        self._scope = hashlib.sha256(token.encode()).hexdigest()[:16] if token else "anonymous"

    async def authorization(self, method: str, url: str, params: dict[str, Any] | None) -> str | None:
        return f"Bearer {self.token}" if self.token else None

    def cache_scope(self, method: str, url: str, params: dict[str, Any] | None) -> str:
        return self._scope

    async def aclose(self) -> None:
        return None


class GitHubAppCredentials:
    kind = "github_app"

    def __init__(
        self,
        app_id: str,
        private_key: str,
        api_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Any = time.time,
    ) -> None:
        self.app_id = str(app_id)
        self.private_key = private_key
        self.clock = clock
        self._http = httpx.AsyncClient(
            base_url=api_url + "/",
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ci-triage-mcp"},
            transport=transport,
            timeout=15,
        )
        self._installations: dict[str, int] = {}
        self._tokens: dict[tuple[int, str, tuple[tuple[str, str], ...]], tuple[str, float]] = {}
        self._lock = anyio.Lock()
        self.minted = 0

    def app_jwt(self) -> str:
        now = int(self.clock())
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.app_id}, self.private_key, algorithm="RS256")

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._http.request(method, path, headers={"Authorization": f"Bearer {self.app_jwt()}"}, **kwargs)
        if not response.is_success:
            from .github import classify

            raise classify(response)
        return response.json()

    async def installation_id(self, owner: str, name: str) -> int:
        key = owner.lower()
        if key not in self._installations:
            data = await self._call("GET", f"/repos/{owner}/{name}/installation")
            self._installations[key] = int(data["id"])
        return self._installations[key]

    async def token(self, owner: str, name: str, permissions: dict[str, str]) -> str:
        installation = await self.installation_id(owner, name)
        key = (installation, name.lower(), tuple(sorted(permissions.items())))
        async with self._lock:
            cached = self._tokens.get(key)
            if cached and cached[1] - REFRESH_MARGIN_S > self.clock():
                return cached[0]
            data = await self._call(
                "POST",
                f"/app/installations/{installation}/access_tokens",
                json={"repositories": [name], "permissions": permissions},
            )
            expires = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")).timestamp()
            self._tokens[key] = (data["token"], expires)
            self.minted += 1
            return data["token"]

    async def authorization(self, method: str, url: str, params: dict[str, Any] | None) -> str | None:
        target = target_repo(method, url, params)
        if target is None:
            from .github import GitHubError

            raise GitHubError("invalid_input", "GitHub App credentials need a repository in every request")
        return f"Bearer {await self.token(*target, permissions_for(method, url))}"

    def cache_scope(self, method: str, url: str, params: dict[str, Any] | None) -> str:
        target = target_repo(method, url, params)
        return f"app{self.app_id}:{target[0].lower() if target else '-'}"

    async def aclose(self) -> None:
        await self._http.aclose()
