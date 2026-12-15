from __future__ import annotations

import argparse
import json
from pathlib import Path

from .run_eval import TASKS, summarise
from .scoring import score_parts


def rescore(results_dir: Path) -> dict:
    tasks = {t["id"]: t for t in json.loads(TASKS.read_text())}
    rows = []
    for line in (results_dir / "results.jsonl").read_text().splitlines():
        row = json.loads(line)
        t = row["transcript"]
        counts = row["checks"].get("writes", {}).get("actual") or row.get("write_counts") or {"rerun": 0, "issue": 0, "comment": 0}
        scored = score_parts(tasks[row["id"]], t["answer"], [c["name"] for c in t["tool_calls"]], t["error"], counts)
        rows.append({**row, **scored, "write_counts": counts})
    summary = json.loads((results_dir / "summary.json").read_text())
    summary.update(summarise(rows))
    summary["rescored_with_current_checks"] = True
    (results_dir / "results.rescored.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    (results_dir / "summary.rescored.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-apply the current checks to saved transcripts. No model calls.")
    parser.add_argument("results_dir", type=Path, nargs="+")
    for directory in parser.parse_args().results_dir:
        summary = rescore(directory)
        print(directory.name, summary["passed"], "/", summary["tasks"], summary["by_dimension"])


if __name__ == "__main__":
    main()
