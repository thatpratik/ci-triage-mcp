from __future__ import annotations

import argparse
from pathlib import Path

from ci_triage_mcp.auth import DEMO_ROLES, SCOPES, mint_token


def main() -> None:
    parser = argparse.ArgumentParser(description="Mint a bearer token for the HTTP server. Only its hash is stored.")
    parser.add_argument("client_id", help=f"a name for the caller; {', '.join(DEMO_ROLES)} get their demo scopes")
    parser.add_argument("--scopes", nargs="*", choices=SCOPES)
    parser.add_argument("--file", type=Path, default=Path(".ci-triage-state/tokens.json"))
    parser.add_argument("--ttl-days", type=int, default=30)
    parser.add_argument("--repos", nargs="*", help="limit this caller to these owner/name or owner/* patterns")
    args = parser.parse_args()
    scopes = tuple(args.scopes) if args.scopes else DEMO_ROLES.get(args.client_id)
    if not scopes:
        parser.error("give --scopes for a client that is not a demo role")
    token = mint_token(args.file, args.client_id, scopes, args.ttl_days, tuple(args.repos) if args.repos else None)
    print(token)


if __name__ == "__main__":
    main()
