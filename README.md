# ci-triage-mcp

An MCP server that helps an agent answer "why did the build go red?". It reads GitHub Actions runs,
jobs and logs, searches the repo's issues and pull requests, finds the commits since the last green
run, and quotes the team's markdown runbooks.

Status: milestone 1 of 4. Read-only, runs locally over stdio. No eval has been run yet, so this
README makes no claims about triage accuracy. See [PLAN.md](PLAN.md) for the full plan.

## Tools

| Tool | What it returns |
|---|---|
| `list_recent_runs` | Recent workflow runs for a repo, failed ones by default |
| `get_run_failure` | A run's failed jobs and steps, with each failing job's log trimmed to the error |
| `search_issues` | Issues and PRs in the repo that match some keywords |
| `find_suspect_changes` | Commits (and their PRs) between the last successful run of the same workflow and branch and the failing run |
| `search_runbooks` | The best-matching sections of the markdown runbooks, quoted |
| `triage_run` | All of the above for one run in a single call |

All tools are marked read-only. Every result has the same shape at the edge: the data it could get,
plus an `unavailable` list.

## When a source fails

The three sources (GitHub Actions, GitHub Issues and PRs, runbooks) fail independently, and a tool
never fails as a whole because one of them did. Instead the result carries entries like:

```json
{"source": "github_issues", "reason": "rate_limited", "detail": "GitHub rate limit: API rate limit exceeded ...", "retry_after_s": 1800}
```

Reasons: `not_configured`, `repo_not_allowed`, `unauthorized`, `forbidden`, `not_found`,
`logs_expired`, `rate_limited`, `timeout`, `upstream_error`, `invalid_input`, `partial`.

How each failure is handled:

- **Rate limits** (403 with `x-ratelimit-remaining: 0`, or 429): retried once if the wait is 10 seconds or
  less, otherwise reported with `retry_after_s` so the agent can say when to try again.
- **Huge logs**: the log is streamed and only the last 5 MB is kept in memory; the excerpt sent to the
  model is the failing step around the first `##[error]` line, capped at 12,000 characters, with
  timestamps and ANSI colour codes removed.
- **Expired logs** (410 or 404 on the log endpoint): the run, jobs and failed steps are still returned;
  `triage_run` falls back to searching with the failed step names.
- **Timeouts**: each source call has its own time limit, so a slow log download doesn't hold up the
  issue search.
- **Repo scope**: with `CI_TRIAGE_REPOS` set, any other repo is refused before a request is made.

## Run it

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12+.

```bash
uv sync
cp .env.example .env
```

Fill in `.env` (it is git-ignored):

| Variable | Meaning |
|---|---|
| `GITHUB_TOKEN` | A fine-grained token with read access to Actions, Contents, Issues, Pull requests and Metadata on the target repos. Public repos work without one at 60 requests an hour, but job logs need a token. |
| `CI_TRIAGE_REPOS` | Comma-separated `owner/name` list the server may read. Empty means any repo the token can see. |
| `CI_TRIAGE_RUNBOOK_DIRS` | Directories of markdown runbooks, separated by `:`. This repo ships three example runbooks in `runbooks/`. |

Optional: `CI_TRIAGE_GITHUB_TIMEOUT_S` (15), `CI_TRIAGE_LOG_TIMEOUT_S` (30),
`CI_TRIAGE_MAX_LOG_BYTES` (5000000), `CI_TRIAGE_MAX_RATE_LIMIT_WAIT_S` (10), `GITHUB_API_URL`.

### In Claude Code

Opening this folder in Claude Code picks up [.mcp.json](.mcp.json) and asks you to approve the
`ci-triage` server. To add it to Claude Code from anywhere else:

```bash
claude mcp add ci-triage -- uv run --directory /path/to/ci-triage-mcp ci-triage-mcp
```

The server reads `.env` from the directory it is started in.

### Any other MCP client

```bash
uv run ci-triage-mcp
```

It speaks MCP over stdin and stdout and prints nothing until a client connects.

## Tests

```bash
uv run pytest
```

The tests make no network calls. GitHub is mocked with [respx](https://lundberg.github.io/respx/), and
the MCP tests drive the real server through the SDK's in-memory client. They cover the happy path,
rate limits (short and long), expired logs, bad tokens, GitHub being unreachable, the repo allow-list,
log trimming and the runbook search.

The GitHub responses in `tests/fixtures/github/` are hand-written in the shape of the GitHub REST API's
documented responses for a made-up repo, `acme/widgets`.

### Recording real runs

```bash
uv run python scripts/record_run.py owner/name RUN_ID
```

This runs `triage_run` against the live API and saves every response it needed, plus the report it
produced, to `tests/fixtures/recorded/owner__name__RUN_ID/`. `tests/test_recorded.py` then replays each
recorded case offline and checks the report comes out the same. The recorder keeps only the API path
of a log (never the signed download URL), drops `email` and avatar fields, and keeps the last 3,000
lines of each log. Review a recording before committing it.

## Known limitations

- Not yet run against a real repo's failures; only against fixtures, plus a check that the server
  starts and answers in Claude Code.
- Error detection in logs is heuristic: it looks for `##[error]` lines and common patterns
  (`FAILED`, `ERROR`, `...Error:`, tracebacks, `npm ERR!`). Unusual tools may need more patterns.
- Logs are fetched for the first three failed jobs of a run only.
- Issue search sends the first four keywords of the error signature. GitHub ANDs search terms, so an
  issue worded differently from the error is missed.
- `find_suspect_changes` looks at the last 20 successful runs of the workflow, and looks up PRs for the
  first 10 commits only.
- Runbook search is keyword-based (BM25 over markdown sections), reads local folders only, and has no
  idea whether a runbook is stale.
- No HTTP transport, auth, scopes or write tools yet: those are milestone 2.
