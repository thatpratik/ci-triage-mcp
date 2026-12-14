from __future__ import annotations

import logging

from .config import Settings
from .server import build_server


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    build_server(Settings.from_env()).run("stdio")


if __name__ == "__main__":
    main()
