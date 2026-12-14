from __future__ import annotations

import json

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from ci_triage_mcp.config import Settings
from ci_triage_mcp.credentials import GitHubAppCredentials, permissions_for, target_repo
from ci_triage_mcp.github import GitHubClient

from .conftest import API, REPO, RUN_ID

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def keypair() -> tuple[str, rsa.RSAPublicKey]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return pem.decode(), key.public_key()


def test_target_repo_and_permissions() -> None:
    assert target_repo("GET", f"/repos/{REPO}/actions/runs/1", None) == ("pandas-dev", "pandas")
    assert target_repo("GET", "/search/issues", {"q": f"repo:{REPO} pixi is:issue"}) == ("pandas-dev", "pandas")
    assert target_repo("GET", "/rate_limit", None) is None
    assert permissions_for("GET", f"/repos/{REPO}/actions/runs/1")["actions"] == "read"
    assert permissions_for("POST", f"/repos/{REPO}/actions/runs/1/rerun-failed-jobs")["actions"] == "write"
    write_issue = permissions_for("POST", f"/repos/{REPO}/issues")
    assert write_issue["issues"] == "write" and write_issue["actions"] == "read"


async def test_installation_tokens_are_scoped_per_repo_and_permission_and_reused(keypair: tuple[str, object]) -> None:
    pem, public = keypair
    now = [1_800_000_000.0]
    creds = GitHubAppCredentials("12345", pem, API, clock=lambda: now[0])
    client = GitHubClient(Settings(), credentials=creds)
    minted: list[dict] = []

    def mint(request: httpx.Request) -> httpx.Response:
        claims = jwt.decode(request.headers["authorization"].split()[1], public, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False, "verify_nbf": False})
        assert claims["iss"] == "12345" and claims["exp"] - claims["iat"] <= 600
        body = json.loads(request.content)
        minted.append(body)
        return httpx.Response(201, json={"token": f"ghs_test{len(minted)}", "expires_at": "2027-01-15T09:00:00Z"})

    with respx.mock() as router:
        install = router.get(f"{API}/repos/{REPO}/installation").respond(json={"id": 777})
        router.post(f"{API}/app/installations/777/access_tokens").mock(side_effect=mint)
        runs = router.get(f"{API}/repos/{REPO}/actions/runs").respond(json={"total_count": 0, "workflow_runs": []})
        rerun = router.post(f"{API}/repos/{REPO}/actions/runs/{RUN_ID}/rerun-failed-jobs").respond(201)
        await client.list_runs(REPO)
        await client.list_runs(REPO)
        await client.rerun_failed_jobs(REPO, RUN_ID)
        now[0] = 1_800_000_000.0 + 10**8
        await client.list_runs(REPO)
    assert install.call_count == 1
    assert [m["repositories"] for m in minted] == [["pandas"], ["pandas"], ["pandas"]]
    assert minted[0]["permissions"]["actions"] == "read" and minted[1]["permissions"]["actions"] == "write"
    assert runs.calls[0].request.headers["authorization"] == runs.calls[1].request.headers["authorization"] == "Bearer ghs_test1"
    assert rerun.calls.last.request.headers["authorization"] == "Bearer ghs_test2"
    assert runs.calls[2].request.headers["authorization"] == "Bearer ghs_test3"


async def test_app_settings_load_key_from_env(keypair: tuple[str, object], tmp_path) -> None:
    pem, _ = keypair
    key_file = tmp_path / "app.pem"
    key_file.write_text(pem)
    s = Settings.from_env({"GITHUB_APP_ID": "9", "GITHUB_APP_PRIVATE_KEY_PATH": str(key_file)}, dotenv=tmp_path / "none")
    client = GitHubClient(s)
    assert client.credentials.kind == "github_app" and client.has_token
    assert "PRIVATE KEY" not in repr(s)
    await client.aclose()
