from __future__ import annotations

import sys
from pathlib import Path

from .run_eval import sanitise


def main() -> None:
    for directory in map(Path, sys.argv[1:]):
        for file in directory.glob("*.json*"):
            text = file.read_text(encoding="utf-8")
            clean = sanitise(text)
            if clean != text:
                file.write_text(clean, encoding="utf-8")
                print(f"redacted {file}")


if __name__ == "__main__":
    main()
