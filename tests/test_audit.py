from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
import respx
from mcp import Client

from ci_triage_mcp.audit import LOGGER
from ci_triage_mcp.config import Settings
from ci_triage_mcp.server import build_server

from .conftest import API, JOB_ID, REPO, RUN_ID

pytestmark = pytest.mark.anyio


class Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(json.loads(record.getMessage()))


@pytest.fixture
def audit() -> Iterator[Collect]:
    handler = Collect()
    LOGGER.addHandler(handler)
    yield handler
    LOGGER.removeHandler(handler)


async def test_every_tool_call_writes_one_audit_line(
    settings: Settings, github_api: respx.MockRouter, audit: Collect
) -> None:
    github_api[f"log_{JOB_ID}"].respond(410, json={"message": "Gone"})
    github_api.post(f"{API}/repos/{REPO}/actions/runs/{RUN_ID}/rerun-failed-jobs").respond(201)
    s = dataclasses.replace(settings, stdio_scopes=frozenset({"ci:read", "ci:rerun"}))
    async with Client(build_server(s)) as client:
        await client.call_tool("get_run_failure", {"repo": REPO, "run_id": RUN_ID})
        await client.call_tool("rerun_failed_jobs", {"repo": REPO, "run_id": RUN_ID})
        await client.call_tool("search_issues", {"repo": REPO, "query": "pixi"})
    read, write, refused = audit.lines
    assert read["tool"] == "get_run_failure" and read["caller"] == "stdio"
    assert read["args"] == {"repo": REPO, "run_id": RUN_ID, "include_logs": True}
    assert read["outcome"] == "partial" and read["unavailable"] == ["github_actions:logs_expired"]
    assert read["scopes"] == ["ci:read", "ci:rerun"]
    assert read["latency_ms"] >= 0 and read["ts"].endswith("+00:00")
    assert write["outcome"] == "rerun_requested"
    assert write["idempotency_key"] == f"rerun:{REPO}:{RUN_ID}:1"
    assert refused["unavailable"] == ["github_issues:missing_scope"]
    assert all("query" not in line["args"] for line in audit.lines)
