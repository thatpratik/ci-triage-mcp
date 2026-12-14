from __future__ import annotations

import dataclasses
from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import httpx
import pytest
import respx
from fakeredis import FakeAsyncRedis, FakeServer
from mcp import Client

from ci_triage_mcp.config import Settings
from ci_triage_mcp.github import GitHubClient
from ci_triage_mcp.server import build_server
from ci_triage_mcp.store import FileStore, MemoryStore, RedisStore

from .conftest import API, REPO, RUN_ID

pytestmark = pytest.mark.anyio


@pytest.fixture(params=["memory", "file", "redis"])
async def store(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[object]:
    if request.param == "memory":
        yield MemoryStore()
    elif request.param == "file":
        yield FileStore(tmp_path / "store.json")
    else:
        s = RedisStore(FakeAsyncRedis(server=FakeServer()))
        yield s
        await s.aclose()


async def test_get_put_and_expiry(store: object) -> None:
    assert await store.get("k") is None
    await store.put("k", {"a": 1})
    assert await store.get("k") == {"a": 1}
    await store.put("gone", {"a": 2}, ttl_s=1)
    await anyio.sleep(1.1)
    assert await store.get("gone") is None


async def test_lock_is_exclusive(store: object) -> None:
    inside = 0
    peak = 0

    async def worker() -> None:
        nonlocal inside, peak
        async with store.lock("same"):
            inside += 1
            peak = max(peak, inside)
            await anyio.sleep(0.02)
            inside -= 1

    async with anyio.create_task_group() as tg:
        for _ in range(5):
            tg.start_soon(worker)
    assert peak == 1


async def test_file_store_survives_a_restart(tmp_path: Path) -> None:
    await FileStore(tmp_path / "s.json").put("k", {"v": 1})
    assert await FileStore(tmp_path / "s.json").get("k") == {"v": 1}


async def test_two_replicas_sharing_redis_rerun_once(settings: Settings, github_api: respx.MockRouter) -> None:
    post = github_api.post(f"{API}/repos/{REPO}/actions/runs/{RUN_ID}/rerun-failed-jobs").respond(201)
    server = FakeServer()
    s = dataclasses.replace(settings, stdio_scopes=frozenset({"ci:rerun"}))
    replicas = [build_server(s, store=RedisStore(FakeAsyncRedis(server=server))) for _ in range(2)]
    outcomes: list[str] = []

    async def call(replica: object) -> None:
        async with Client(replica) as client:
            result = await client.call_tool("rerun_failed_jobs", {"repo": REPO, "run_id": RUN_ID})
            outcomes.append(result.structured_content["outcome"])

    async with anyio.create_task_group() as tg:
        for replica in replicas * 3:
            tg.start_soon(call, replica)
    assert sorted(outcomes) == ["already_requested"] * 5 + ["rerun_requested"]
    assert post.call_count == 1


async def test_etag_revalidation_returns_cached_body_on_304() -> None:
    cache = MemoryStore()
    client = GitHubClient(Settings(github_token="t"), cache=cache)
    body = {"total_count": 1, "workflow_runs": [{"id": 1}]}
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.headers.get("if-none-match") == '"abc"':
            return httpx.Response(304)
        return httpx.Response(200, json=body, headers={"etag": '"abc"'})

    with respx.mock() as router:
        router.get(f"{API}/repos/{REPO}/actions/runs").mock(side_effect=handler)
        first = await client.list_runs(REPO)
        second = await client.list_runs(REPO)
        other = GitHubClient(Settings(github_token="someone-else"), cache=cache)
        third = await other.list_runs(REPO)
    assert first == second == third == [{"id": 1}]
    assert client.cache_hits == 1 and other.cache_hits == 0
    assert "if-none-match" not in seen[0].headers
    assert seen[1].headers["if-none-match"] == '"abc"'
    assert "if-none-match" not in seen[2].headers
