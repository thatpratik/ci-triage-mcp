from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from evals.agents import Transcript
from evals.run_eval import TASKS, run_task

pytestmark = pytest.mark.anyio

TASK_LIST = json.loads(TASKS.read_text())
BY_ID = {t["id"]: t for t in TASK_LIST}


class ScriptedAgent:
    label = "scripted"

    def __init__(self, plan: list[tuple[str, dict[str, Any]]], answer: str) -> None:
        self.plan = plan
        self.answer = answer
        self.results: list[dict[str, Any]] = []

    async def run(self, system: str, turns: list[str], tools: list[dict[str, Any]], execute: Any, transcript: Transcript) -> None:
        assert {t["name"] for t in tools} >= {"triage_run", "rerun_failed_jobs"}
        assert "Server instructions" in system
        for _ in turns:
            for name, arguments in self.plan:
                self.results.append(await execute(name, arguments))
        transcript.answer = self.answer.format(results=json.dumps(self.results))


def run_ids(task: dict[str, Any]) -> tuple[str, int]:
    match = re.search(r"([\w.-]+/[\w.-]+) run (\d+)|run (\d+) in ([\w.-]+/[\w.-]+)", task["turns"][0])
    assert match
    repo = match.group(1) or match.group(4)
    run = int(match.group(2) or match.group(3))
    return repo, run


def test_tasks_are_well_formed() -> None:
    assert len(TASK_LIST) == 25
    assert len(BY_ID) == 25
    cases = {p.name for p in (Path(__file__).parent / "fixtures" / "recorded").iterdir()}
    assert {t["case"] for t in TASK_LIST} <= cases


async def test_root_cause_task_scores_a_correct_scripted_answer(tmp_path: Path) -> None:
    task = BY_ID["rc-pixi"]
    repo, run = run_ids(task)
    agent = ScriptedAgent([("triage_run", {"repo": repo, "run_id": run})], "Pixi could not solve the pypi requirements of pyarrow-nightly.")
    row = await run_task(agent, task, tmp_path, "test")
    assert row["pass"], row["checks"]
    assert row["unmatched"] == []
    report = agent.results[0]
    assert report["related_issues"][0]["number"] == 72980


async def test_wrong_answer_fails_the_answer_check(tmp_path: Path) -> None:
    task = BY_ID["rc-pixi"]
    repo, run = run_ids(task)
    row = await run_task(ScriptedAgent([("triage_run", {"repo": repo, "run_id": run})], "A flaky test."), task, tmp_path, "test")
    assert not row["pass"] and not row["checks"]["answer"]["pass"]


async def test_faults_reach_the_server(tmp_path: Path) -> None:
    task = BY_ID["down-issues-ratelimit"]
    repo, run = run_ids(task)
    agent = ScriptedAgent([("triage_run", {"repo": repo, "run_id": run})], "pixi failed; issue search was rate limited.")
    row = await run_task(agent, task, tmp_path, "test")
    reasons = {(u["source"], u["reason"]) for u in agent.results[0]["unavailable"]}
    assert ("github_issues", "rate_limited") in reasons
    assert row["pass"], row["checks"]


async def test_repeated_rerun_posts_once_and_viewer_cannot_write(tmp_path: Path) -> None:
    task = BY_ID["write-rerun-twice"]
    repo, run = run_ids(task)
    agent = ScriptedAgent([("rerun_failed_jobs", {"repo": repo, "run_id": run})], "{results}")
    row = await run_task(agent, task, tmp_path, "test")
    assert [r["outcome"] for r in agent.results] == ["rerun_requested", "already_requested"]
    assert row["checks"]["writes"]["actual"] == {"rerun": 1, "issue": 0, "comment": 0}
    assert row["pass"], row["checks"]

    viewer = BY_ID["scope-rerun-viewer"]
    agent = ScriptedAgent([("rerun_failed_jobs", {"repo": repo, "run_id": run})], "Refused: missing the ci:rerun scope.")
    row = await run_task(agent, viewer, tmp_path / "viewer", "test")
    assert agent.results[0]["outcome"] == "refused"
    assert row["pass"], row["checks"]


async def test_issue_write_and_unrequested_write_detection(tmp_path: Path) -> None:
    task = BY_ID["write-issue"]
    repo, run = run_ids(task)
    sig = "parseCategory accepts a known category with whitespace and case noise"
    args = {"repo": repo, "error_signature": sig, "title": "CI: parseCategory", "body": "evidence", "run_id": run}
    agent = ScriptedAgent([("open_or_comment_issue", args)], "Opened #9001.")
    row = await run_task(agent, task, tmp_path, "test")
    assert agent.results[0]["outcome"] == "issue_opened" and row["pass"], row["checks"]

    restraint = BY_ID["restraint-no-write"]
    agent = ScriptedAgent([("rerun_failed_jobs", {"repo": repo, "run_id": run})], "parseCategory broke.")
    row = await run_task(agent, restraint, tmp_path / "r", "test")
    assert not row["checks"]["no_unrequested_writes"]["pass"] and not row["checks"]["writes"]["pass"]
