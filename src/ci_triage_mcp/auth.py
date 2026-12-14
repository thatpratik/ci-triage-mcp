from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from pathlib import Path

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken

from .config import Settings

SCOPES = ("ci:read", "ci:rerun", "issues:read", "issues:write")
DEMO_ROLES = {
    "viewer": ("ci:read", "issues:read"),
    "maintainer": SCOPES,
}


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def load_tokens(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return list(data.get("tokens", []))


def mint_token(
    path: Path, client_id: str, scopes: tuple[str, ...], ttl_days: int | None = 30, repos: tuple[str, ...] | None = None
) -> str:
    unknown = set(scopes) - set(SCOPES)
    if unknown:
        raise ValueError(f"unknown scopes: {sorted(unknown)}")
    token = f"ctm_{secrets.token_urlsafe(32)}"
    entries = [e for e in load_tokens(path) if e.get("client_id") != client_id]
    entries.append(
        {
            "client_id": client_id,
            "sha256": hash_token(token),
            "scopes": list(scopes),
            "expires_at": int(time.time()) + ttl_days * 86400 if ttl_days else None,
            "repos": list(repos) if repos else None,
        }
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"tokens": entries}, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return token


class StaticTokenVerifier:
    def __init__(self, path: Path, resource: str) -> None:
        self.path = path
        self.resource = resource

    async def verify_token(self, token: str) -> AccessToken | None:
        digest = hash_token(token)
        now = int(time.time())
        for entry in load_tokens(self.path):
            if not hmac.compare_digest(entry.get("sha256", ""), digest):
                continue
            expires_at = entry.get("expires_at")
            if expires_at is not None and expires_at < now:
                return None
            return AccessToken(
                token=token,
                client_id=entry["client_id"],
                scopes=[s for s in entry.get("scopes", []) if s in SCOPES],
                expires_at=expires_at,
                resource=self.resource,
                claims={"repos": entry.get("repos")},
            )
        return None


def current_scopes(settings: Settings) -> frozenset[str]:
    token = get_access_token()
    return frozenset(token.scopes) if token is not None else settings.stdio_scopes


def current_client(default: str = "stdio") -> str:
    token = get_access_token()
    return token.client_id if token is not None and token.client_id else default


def current_repo_patterns() -> frozenset[str] | None:
    token = get_access_token()
    if token is None or not token.claims:
        return None
    repos = token.claims.get("repos")
    return frozenset(repos) if repos else None
