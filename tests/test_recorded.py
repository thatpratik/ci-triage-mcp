from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from mcp import Client

from ci_triage_mcp.config import Settings
from ci_triage_mcp.recording import recorded_timeouts, replay_responses, request_key
from ci_triage_mcp.server import build_server

from .conftest import RUNBOOKS

RECORDED = Path(__file__).parent / "fixtures" / "recorded"
CASES = sorted(p for p in RECORDED.glob("*") if (p / "manifest.json").is_file()) if RECORDED.is_dir() else []


@pytest.mark.anyio
@pytest.mark.parametrize("case_dir", CASES, ids=[p.name for p in CASES])
async def test_recorded_run_replays_to_the_same_report(case_dir: Path) -> None:
    case = json.loads((case_dir / "case.json").read_text())
    expected = json.loads((case_dir / "expected_report.json").read_text())
    responses = replay_responses(case_dir)
    timeouts = recorded_timeouts(case_dir)
    unmatched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request_key(request)
        if key in timeouts:
            raise httpx.ReadTimeout("recorded timeout", request=request)
        if key not in responses:
            unmatched.append(key)
            return httpx.Response(599, json={"message": f"not recorded: {key}"})
        return responses[key]

    settings = Settings(
        github_token="replay" if case.get("authenticated") else None,
        runbook_dirs=(RUNBOOKS,),
        allowed_repos=frozenset({case["repo"].lower()}),
    )
    with respx.mock() as router:
        router.route(host="api.github.com").mock(side_effect=handler)
        async with Client(build_server(settings)) as client:
            result = await client.call_tool("triage_run", {"repo": case["repo"], "run_id": case["run_id"]})
    assert unmatched == []
    assert normalise_timeouts(result.structured_content) == normalise_timeouts(expected)


def normalise_timeouts(report: dict) -> dict:
    return {
        **report,
        "unavailable": [
            {**u, "detail": "timeout"} if u["reason"] == "timeout" else u for u in report["unavailable"]
        ],
    }


def test_scrub_removes_emails_and_tokens() -> None:
    from ci_triage_mcp.recording import scrub

    data = {"email": "a@b.co", "body": "Co-authored-by: X <x.y+z@mail.example.org> ghp_abcdefghijklmnop1234", "n": 1}
    assert scrub(data) == {"body": "Co-authored-by: X <<email>> <redacted-token>", "n": 1}


@pytest.mark.parametrize("case_dir", CASES, ids=[p.name for p in CASES])
def test_recordings_hold_no_emails_or_tokens(case_dir: Path) -> None:
    from ci_triage_mcp.recording import EMAIL, SECRET

    for file in case_dir.iterdir():
        text = file.read_text(encoding="utf-8")
        assert not EMAIL.search(text), f"{file.name}: {EMAIL.search(text).group(0)}"
        assert not SECRET.search(text), file.name
        assert "sig=" not in text, file.name
