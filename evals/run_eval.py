from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp import Client

from ci_triage_mcp.audit import configure_audit_log
from ci_triage_mcp.config import _load_dotenv

from .agents import SYSTEM_PROMPT, ToolCall, Transcript, elapsed, make_agent
from .environment import ROOT, build_environment
from .scoring import score, write_counts

TASKS = Path(__file__).resolve().parent / "tasks.json"
ORG_ID = re.compile(r"\borg_[A-Za-z0-9]{8,}")


def sanitise(text: str) -> str:
    return ORG_ID.sub("org_<redacted>", text)
RESULTS = Path(__file__).resolve().parent / "results"


def load_env() -> None:
    import os

    for key, value in _load_dotenv(ROOT / ".env").items():
        if key in ("ANTHROPIC_API_KEY", "GROQ_API_KEY") and value:
            os.environ.setdefault(key, value)


async def run_task(agent: Any, task: dict[str, Any], work: Path, server_variant: str) -> dict[str, Any]:
    env = build_environment(task, work / task["id"])
    transcript = Transcript()
    start = time.perf_counter()
    async with Client(env.server) as client:
        listed = (await client.list_tools()).tools
        tools = [{"name": t.name, "description": t.description or "", "input_schema": t.input_schema} for t in listed]
        instructions = client.instructions or ""

        async def execute(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            call = ToolCall(name=name, arguments=arguments)
            transcript.tool_calls.append(call)
            try:
                result = await client.call_tool(name, arguments)
                call.result = result.structured_content or {"content": [getattr(c, "text", "") for c in result.content]}
                if result.is_error:
                    call.result = {"error": [getattr(c, "text", "") for c in result.content]}
            except Exception as exc:
                call.result = {"error": f"{type(exc).__name__}: {exc}"}
            return call.result

        system = SYSTEM_PROMPT + ("\n\nServer instructions:\n" + instructions if instructions else "")
        try:
            await agent.run(system, task["turns"], tools, execute, transcript)
        except Exception as exc:
            transcript.error = f"{type(exc).__name__}: {exc}"[:500]
    transcript.seconds = elapsed(start)
    scored = score(task, transcript, env.traffic)
    return {
        **scored,
        "server": server_variant,
        "transcript": asdict(transcript),
        "github_requests": len(env.traffic.requests),
        "write_counts": write_counts(env.traffic),
        "unmatched": env.traffic.unmatched,
    }


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_dim: dict[str, list[bool]] = {}
    by_check: dict[str, list[bool]] = {}
    for row in rows:
        by_dim.setdefault(row["dimension"], []).append(row["pass"])
        for name, check in row["checks"].items():
            by_check.setdefault(name, []).append(check["pass"])
    t = [r["transcript"] for r in rows]
    return {
        "tasks": len(rows),
        "passed": sum(r["pass"] for r in rows),
        "by_dimension": {k: f"{sum(v)}/{len(v)}" for k, v in sorted(by_dim.items())},
        "by_check": {k: f"{sum(v)}/{len(v)}" for k, v in sorted(by_check.items())},
        "model_calls": sum(x["model_calls"] for x in t),
        "tool_calls": sum(len(x["tool_calls"]) for x in t),
        "input_tokens": sum(x["input_tokens"] for x in t),
        "cache_read_tokens": sum(x["cache_read_tokens"] for x in t),
        "output_tokens": sum(x["output_tokens"] for x in t),
        "seconds": round(sum(x["seconds"] for x in t), 1),
        "errors": [r["id"] for r in rows if r["transcript"]["error"]],
    }


async def main_async(args: argparse.Namespace) -> None:
    load_env()
    tasks = json.loads(TASKS.read_text())
    if args.only:
        tasks = [t for t in tasks if t["id"] in set(args.only)]
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir = RESULTS / f"{stamp}_{args.model.replace(':', '_').replace('/', '-')}_{args.label}"
    out_dir.mkdir(parents=True, exist_ok=True)
    configure_audit_log(out_dir / "audit.jsonl")
    agent = make_agent(args.model, patient=args.patient)
    partial = out_dir / "results.partial.jsonl"
    rows: list[dict[str, Any]] = []
    semaphore = asyncio.Semaphore(args.concurrency)

    async def one(task: dict[str, Any]) -> None:
        async with semaphore:
            for attempt in range(args.repeats):
                row = await run_task(agent, task, out_dir / "state" / str(attempt), args.label)
                row["attempt"] = attempt
                rows.append(row)
                with partial.open("a") as handle:
                    handle.write(sanitise(json.dumps(row, ensure_ascii=False)) + "\n")
                mark = "PASS" if row["pass"] else "FAIL"
                failed = [k for k, v in row["checks"].items() if not v["pass"]]
                print(f"{mark} {task['id']} {failed if failed else ''}", flush=True)

    await asyncio.gather(*(one(t) for t in tasks))
    rows.sort(key=lambda r: (r["id"], r["attempt"]))
    summary = {"model": agent.label, "label": args.label, "started": stamp, **summarise(rows)}
    (out_dir / "results.jsonl").write_text(sanitise("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)))
    (out_dir / "summary.json").write_text(sanitise(json.dumps(summary, indent=2) + "\n"))
    print(json.dumps(summary, indent=2))
    print(f"results in {out_dir}")


def main() -> None:
    import logging

    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="Run the ci-triage eval against recorded GitHub data.")
    parser.add_argument("--model", default="groq:openai/gpt-oss-120b", help="groq:<model> or anthropic:<model>[:effort]")
    parser.add_argument("--label", default="baseline", help="name for this server version, used in the results folder")
    parser.add_argument("--only", nargs="*", help="task ids to run")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--patient", action="store_true", help="wait out long provider rate limits instead of failing the task")
    asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    main()
