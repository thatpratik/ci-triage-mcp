from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ci_triage_mcp.config import Settings
from ci_triage_mcp.github import GitHubClient
from ci_triage_mcp.recording import ReplayTransport, request_key
from ci_triage_mcp.server import build_server
from ci_triage_mcp.store import MemoryStore

ROOT = Path(__file__).resolve().parent.parent
RECORDED = ROOT / "tests" / "fixtures" / "recorded"
RUNBOOKS = ROOT / "runbooks"

FAULTS: dict[str, tuple[re.Pattern[str], httpx.Response]] = {
    "logs_expired": (re.compile(r"^GET .*/actions/jobs/\d+/logs$"), httpx.Response(410, json={"message": "Gone"})),
    "issues_rate_limited": (
        re.compile(r"^GET /search/issues"),
        httpx.Response(
            403,
            json={"message": "API rate limit exceeded for user ID 1."},
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "4102444800"},
        ),
    ),
    "github_down": (re.compile(r".*"), httpx.Response(503, json={"message": "Service Unavailable"})),
}


@dataclass
class Traffic:
    requests: list[str] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)


class EvalTransport(httpx.AsyncBaseTransport):
    def __init__(self, case_dir: Path, faults: list[str], traffic: Traffic) -> None:
        self.replay = ReplayTransport(case_dir)
        self.faults = [FAULTS[name] for name in faults]
        self.traffic = traffic
        self.issue_number = 9000

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        key = request_key(request)
        self.traffic.requests.append(key)
        for pattern, response in self.faults:
            if pattern.match(key):
                return httpx.Response(response.status_code, headers=response.headers, content=response.content, request=request)
        if request.method == "POST":
            self.traffic.writes.append(key)
            if key.endswith("/rerun-failed-jobs"):
                return httpx.Response(201, json={}, request=request)
            if key.endswith("/comments"):
                return httpx.Response(201, json={"id": len(self.traffic.writes)}, request=request)
            if key.endswith("/issues"):
                self.issue_number += 1
                repo = key.split("/repos/", 1)[1].rsplit("/issues", 1)[0]
                return httpx.Response(
                    201,
                    json={"number": self.issue_number, "html_url": f"https://github.com/{repo}/issues/{self.issue_number}"},
                    request=request,
                )
        if key in self.replay.responses or key in self.replay.timeouts:
            return await self.replay.handle_async_request(request)
        if request.url.path.endswith("/comments"):
            return httpx.Response(200, json=[], request=request)
        if request.url.path == "/search/issues":
            return httpx.Response(200, json={"total_count": 0, "incomplete_results": False, "items": []}, request=request)
        self.traffic.unmatched.append(key)
        return httpx.Response(404, json={"message": "Not Found"}, request=request)


@dataclass
class Environment:
    server: Any
    traffic: Traffic


def build_environment(task: dict[str, Any], state_dir: Path) -> Environment:
    case = json.loads((RECORDED / task["case"] / "case.json").read_text())
    conditions = task.get("conditions", {})
    settings = Settings(
        github_token="eval",
        allowed_repos=frozenset(conditions.get("allowed_repos", [case["repo"].lower()])),
        runbook_dirs=(RUNBOOKS,),
        stdio_scopes=frozenset(conditions.get("scopes", ["ci:read", "issues:read"])),
        disabled_sources=frozenset(conditions.get("disabled_sources", [])),
        state_dir=state_dir,
        etag_cache=False,
        max_rate_limit_wait_s=0,
    )
    traffic = Traffic()
    transport = EvalTransport(RECORDED / task["case"], conditions.get("faults", []), traffic)
    github = GitHubClient(settings, transport=transport)
    return Environment(server=build_server(settings, github=github, store=MemoryStore()), traffic=traffic)

