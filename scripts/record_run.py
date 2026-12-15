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


def case_settings(repo: str) -> Settings:
    settings = Settings.from_env(dotenv=ROOT / ".env")
    return Settings(
        **{**settings.__dict__, "runbook_dirs": (ROOT / "runbooks",), "allowed_repos": frozenset({repo.lower()}), "etag_cache": False}
    )


async def rebuild(out: Path) -> None:
    case = json.loads((out / "case.json").read_text(encoding="utf-8"))
    settings = case_settings(case["repo"])
    replay = GitHubClient(settings, transport=ReplayTransport(out))
    try:
        report = await TriageService(settings, replay).triage(case["repo"], case["run_id"])
    finally:
        await replay.aclose()
    (out / "expected_report.json").write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    print(f"rebuilt {out.name}: unavailable {[(u.source, u.reason) for u in report.unavailable]}")


async def record(repo: str, run_id: int, out: Path) -> None:
    settings = case_settings(repo)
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
    parser.add_argument("repo", nargs="?")
    parser.add_argument("run_id", type=int, nargs="?")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--rebuild", action="store_true", help="rebuild every expected_report.json from the saved responses, offline")
    args = parser.parse_args()
    if args.rebuild:
        for case in sorted((ROOT / "tests" / "fixtures" / "recorded").iterdir()):
            if (case / "manifest.json").is_file():
                anyio.run(rebuild, case)
        return
    if not args.repo or args.run_id is None:
        parser.error("repo and run_id are required unless --rebuild is given")
    out = args.out or ROOT / "tests" / "fixtures" / "recorded" / f"{args.repo.replace('/', '__')}__{args.run_id}"
    anyio.run(record, args.repo, args.run_id, out)


if __name__ == "__main__":
    main()
