from __future__ import annotations

import argparse
import json
from pathlib import Path

import anyio

from ci_triage_mcp.config import Settings
from ci_triage_mcp.github import GitHubClient
from ci_triage_mcp.recording import RecordingTransport, ReplayTransport
from ci_triage_mcp.service import TriageService

ROOT = Path(__file__).resolve().parent.parent


async def record(repo: str, run_id: int, out: Path) -> None:
    settings = Settings.from_env(dotenv=ROOT / ".env")
    settings = Settings(
        **{**settings.__dict__, "runbook_dirs": (ROOT / "runbooks",), "allowed_repos": frozenset({repo.lower()})}
    )
    host = settings.github_api_url.split("://", 1)[-1].split("/", 1)[0]
    transport = RecordingTransport(host)
    client = GitHubClient(settings, transport=transport)
    try:
        live = await TriageService(settings, client).triage(repo, run_id)
    finally:
        await client.aclose()
    transport.save(out)
    replay = GitHubClient(settings, transport=ReplayTransport(out))
    try:
        report = await TriageService(settings, replay).triage(repo, run_id)
    finally:
        await replay.aclose()
    (out / "case.json").write_text(json.dumps({"repo": repo, "run_id": run_id, "authenticated": client.has_token}, indent=2) + "\n", encoding="utf-8")
    (out / "expected_report.json").write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    print(f"recorded {len(transport.entries)} responses to {out}")
    print(f"live unavailable: {[(u.source, u.reason) for u in live.unavailable]}")
    print(f"replay unavailable: {[(u.source, u.reason) for u in report.unavailable]}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Record the GitHub responses triage_run needs for one run.")
    parser.add_argument("repo")
    parser.add_argument("run_id", type=int)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    out = args.out or ROOT / "tests" / "fixtures" / "recorded" / f"{args.repo.replace('/', '__')}__{args.run_id}"
    anyio.run(record, args.repo, args.run_id, out)


if __name__ == "__main__":
    main()
