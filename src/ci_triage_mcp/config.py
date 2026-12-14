from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


def _load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def api_base_url(url: str | None) -> str:
    if not url:
        return "https://api.github.com"
    parsed = urlsplit(url.strip().rstrip("/"))
    scheme = parsed.scheme or "https"
    host = (parsed.netloc or parsed.path).lower()
    path = parsed.path if parsed.netloc else ""
    if host in ("github.com", "www.github.com", "api.github.com"):
        return "https://api.github.com"
    if host.endswith(".ghe.com"):
        return f"{scheme}://{host if host.startswith('api.') else 'api.' + host}"
    if path.rstrip("/").endswith("/api/v3"):
        return f"{scheme}://{host}{path.rstrip('/')}"
    return f"{scheme}://{host}/api/v3"


def repo_matches(repo: str, patterns: frozenset[str]) -> bool:
    owner, _, name = repo.lower().partition("/")
    for pattern in patterns:
        p_owner, _, p_name = pattern.lower().partition("/")
        if p_owner == owner and p_name in ("*", name):
            return True
    return False


def _private_key(values: dict[str, str]) -> str | None:
    if values.get("GITHUB_APP_PRIVATE_KEY_PATH"):
        return Path(values["GITHUB_APP_PRIVATE_KEY_PATH"]).expanduser().read_text(encoding="utf-8")
    raw = values.get("GITHUB_APP_PRIVATE_KEY")
    return raw.replace("\\n", "\n") if raw else None


def _csv(value: str) -> frozenset[str]:
    return frozenset(v.strip() for v in value.replace(" ", ",").split(",") if v.strip())


@dataclass(frozen=True)
class Settings:
    github_token: str | None = field(default=None, repr=False)
    github_api_url: str = "https://api.github.com"
    allowed_repos: frozenset[str] = field(default_factory=frozenset)
    runbook_dirs: tuple[Path, ...] = ()
    github_timeout_s: float = 15.0
    log_timeout_s: float = 30.0
    max_log_bytes: int = 5_000_000
    max_rate_limit_wait_s: float = 10.0
    disabled_sources: frozenset[str] = field(default_factory=frozenset)
    stdio_scopes: frozenset[str] = frozenset({"ci:read", "issues:read"})
    tokens_file: Path | None = None
    state_dir: Path = Path(".ci-triage-state")
    http_host: str = "127.0.0.1"
    http_port: int = 8000
    public_url: str | None = None
    issuer_url: str | None = None
    store_kind: str = "file"
    redis_url: str | None = None
    etag_cache: bool = True
    audit_log: Path | None = None
    github_app_id: str | None = None
    github_app_private_key: str | None = field(default=None, repr=False)

    def repo_allowed(self, repo: str) -> bool:
        return repo_matches(repo, self.allowed_repos)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None, dotenv: Path | None = None) -> Settings:
        merged: dict[str, str] = {}
        merged.update(_load_dotenv(dotenv or Path.cwd() / ".env"))
        merged.update(env if env is not None else dict(os.environ))
        repos = frozenset(
            r.strip().lower() for r in merged.get("CI_TRIAGE_REPOS", "").split(",") if r.strip()
        )
        dirs = tuple(
            Path(d).expanduser() for d in merged.get("CI_TRIAGE_RUNBOOK_DIRS", "").split(os.pathsep) if d.strip()
        )
        return cls(
            github_token=merged.get("GITHUB_TOKEN") or None,
            github_api_url=api_base_url(merged.get("GITHUB_API_URL") or merged.get("GITHUB_SERVER_URL")),
            allowed_repos=repos,
            runbook_dirs=dirs,
            github_timeout_s=float(merged.get("CI_TRIAGE_GITHUB_TIMEOUT_S", 15.0)),
            log_timeout_s=float(merged.get("CI_TRIAGE_LOG_TIMEOUT_S", 30.0)),
            max_log_bytes=int(merged.get("CI_TRIAGE_MAX_LOG_BYTES", 5_000_000)),
            max_rate_limit_wait_s=float(merged.get("CI_TRIAGE_MAX_RATE_LIMIT_WAIT_S", 10.0)),
            disabled_sources=_csv(merged.get("CI_TRIAGE_DISABLED_SOURCES", "")),
            stdio_scopes=_csv(merged.get("CI_TRIAGE_STDIO_SCOPES", "ci:read,issues:read")),
            tokens_file=Path(merged["CI_TRIAGE_TOKENS_FILE"]).expanduser() if merged.get("CI_TRIAGE_TOKENS_FILE") else None,
            state_dir=Path(merged.get("CI_TRIAGE_STATE_DIR", ".ci-triage-state")).expanduser(),
            http_host=merged.get("CI_TRIAGE_HTTP_HOST", "127.0.0.1"),
            http_port=int(merged.get("CI_TRIAGE_HTTP_PORT", 8000)),
            public_url=merged.get("CI_TRIAGE_PUBLIC_URL") or None,
            issuer_url=merged.get("CI_TRIAGE_ISSUER_URL") or None,
            store_kind=merged.get("CI_TRIAGE_STORE", "file"),
            redis_url=merged.get("CI_TRIAGE_REDIS_URL") or None,
            etag_cache=merged.get("CI_TRIAGE_ETAG_CACHE", "1").lower() not in ("0", "false", "no"),
            audit_log=Path(merged["CI_TRIAGE_AUDIT_LOG"]).expanduser() if merged.get("CI_TRIAGE_AUDIT_LOG") else None,
            github_app_id=merged.get("GITHUB_APP_ID") or None,
            github_app_private_key=_private_key(merged),
        )

    @property
    def resource_url(self) -> str:
        return self.public_url or f"http://{self.http_host}:{self.http_port}/mcp"
