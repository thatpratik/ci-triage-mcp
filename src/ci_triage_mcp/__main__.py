from __future__ import annotations

import argparse
import logging

from .config import Settings
from .server import build_server


def main() -> None:
    parser = argparse.ArgumentParser(prog="ci-triage-mcp", description="CI triage MCP server")
    parser.add_argument("--http", action="store_true", help="serve streamable HTTP with bearer-token auth instead of stdio")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    settings = Settings.from_env()
    if args.host or args.port:
        settings = Settings(
            **{**settings.__dict__, "http_host": args.host or settings.http_host, "http_port": args.port or settings.http_port}
        )
    if args.http:
        server = build_server(settings, http=True)
        server.run("streamable-http", host=settings.http_host, port=settings.http_port)
    else:
        build_server(settings).run("stdio")


if __name__ == "__main__":
    main()
