from __future__ import annotations

import dataclasses
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
import uvicorn
from mcp import Client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from ci_triage_mcp.auth import mint_token
from ci_triage_mcp.config import Settings
from ci_triage_mcp.server import build_server

from .conftest import API, REPO, RUN_ID

pytestmark = pytest.mark.anyio


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def http_server(settings: Settings, tmp_path: Path) -> Iterator[dict[str, Any]]:
    port = free_port()
    tokens = tmp_path / "tokens.json"
    viewer = mint_token(tokens, "viewer", ("ci:read", "issues:read"))
    maintainer = mint_token(tokens, "maintainer", ("ci:read", "ci:rerun", "issues:read", "issues:write"))
    expired = mint_token(tokens, "old", ("ci:read",), ttl_days=-1)
    s = dataclasses.replace(settings, tokens_file=tokens, http_port=port, stdio_scopes=frozenset())
    app = build_server(s, http=True).streamable_http_app(host="127.0.0.1")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    yield {"url": f"http://127.0.0.1:{port}/mcp", "viewer": viewer, "maintainer": maintainer, "expired": expired}
    server.should_exit = True
    thread.join(timeout=10)


def connect(url: str, token: str) -> Client:
    http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    return Client(streamable_http_client(url, http_client=http))


async def test_requests_without_a_valid_token_get_401(http_server: dict[str, Any]) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.route(host="127.0.0.1").pass_through()
        async with httpx.AsyncClient() as client:
            body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            missing = await client.post(http_server["url"], json=body)
            wrong = await client.post(http_server["url"], json=body, headers={"Authorization": "Bearer nope"})
            expired = await client.post(
                http_server["url"], json=body, headers={"Authorization": f"Bearer {http_server['expired']}"}
            )
    assert missing.status_code == wrong.status_code == expired.status_code == 401
    assert "resource_metadata" in missing.headers["www-authenticate"]


async def test_viewer_reads_but_cannot_write(http_server: dict[str, Any], github_api: respx.MockRouter) -> None:
    github_api.route(host="127.0.0.1").pass_through()
    post = github_api.post(f"{API}/repos/{REPO}/actions/runs/{RUN_ID}/rerun-failed-jobs").respond(201)
    async with connect(http_server["url"], http_server["viewer"]) as client:
        runs = (await client.call_tool("list_recent_runs", {"repo": REPO})).structured_content
        rerun = (await client.call_tool("rerun_failed_jobs", {"repo": REPO, "run_id": RUN_ID})).structured_content
    assert [r["id"] for r in runs["runs"]] == [49365992276, 49263589226, 49263588920]
    assert rerun["outcome"] == "refused" and rerun["unavailable"][0]["reason"] == "missing_scope"
    assert not post.called


async def test_maintainer_can_rerun_once(http_server: dict[str, Any], github_api: respx.MockRouter) -> None:
    github_api.route(host="127.0.0.1").pass_through()
    post = github_api.post(f"{API}/repos/{REPO}/actions/runs/{RUN_ID}/rerun-failed-jobs").respond(201)
    async with connect(http_server["url"], http_server["maintainer"]) as client:
        first = (await client.call_tool("rerun_failed_jobs", {"repo": REPO, "run_id": RUN_ID})).structured_content
        again = (await client.call_tool("rerun_failed_jobs", {"repo": REPO, "run_id": RUN_ID})).structured_content
    assert (first["outcome"], again["outcome"]) == ("rerun_requested", "already_requested")
    assert "maintainer" in again["detail"]
    assert post.call_count == 1


async def test_token_limited_to_other_repos_is_refused(settings: Settings, tmp_path: Path) -> None:
    port = free_port()
    tokens = tmp_path / "scoped.json"
    other = mint_token(tokens, "team-x", ("ci:read", "ci:rerun"), repos=("team-x/*",))
    s = dataclasses.replace(settings, tokens_file=tokens, http_port=port, stdio_scopes=frozenset())
    app = build_server(s, http=True).streamable_http_app(host="127.0.0.1")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    try:
        with respx.mock(assert_all_called=False) as router:
            router.route(host="127.0.0.1").pass_through()
            github = router.route(host="api.github.com").respond(200, json={})
            async with connect(f"http://127.0.0.1:{port}/mcp", other) as client:
                runs = (await client.call_tool("list_recent_runs", {"repo": REPO})).structured_content
                rerun = (await client.call_tool("rerun_failed_jobs", {"repo": REPO, "run_id": RUN_ID})).structured_content
        assert runs["unavailable"][0]["reason"] == "repo_not_allowed"
        assert "does not cover" in runs["unavailable"][0]["detail"]
        assert rerun["outcome"] == "refused" and rerun["unavailable"][0]["reason"] == "repo_not_allowed"
        assert not github.called
    finally:
        server.should_exit = True
        thread.join(timeout=10)
