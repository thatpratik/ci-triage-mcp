# ci-triage-mcp

An MCP server that helps an agent answer "why did the build go red?". It reads GitHub Actions runs,
jobs and logs, searches the repo's issues and pull requests, finds the commits since the last green
run, and quotes the team's markdown runbooks.

Status: milestone 2 of 4. For use across a larger organisation, see [docs/enterprise.md](docs/enterprise.md). Runs over stdio or streamable HTTP with bearer tokens and scopes, and has two
write tools that are safe to retry. No eval has been run yet, so this README makes no claims about triage
accuracy. See [PLAN.md](PLAN.md) for the full plan.

## Tools

| Tool | What it returns |
|---|---|
| `list_recent_runs` | Recent workflow runs for a repo, failed ones by default |
| `get_run_failure` | A run's failed jobs and steps, with each failing job's log trimmed to the error |
| `search_issues` | Issues and PRs in the repo that match some keywords |
| `find_suspect_changes` | Commits (and their PRs) between the last successful run of the same workflow and branch and the failing run |
| `search_runbooks` | The best-matching sections of the markdown runbooks, quoted |
| `triage_run` | All of the above for one run in a single call |
| `rerun_failed_jobs` | Re-runs the failed jobs of a failed run, once per run attempt (scope `ci:rerun`) |
| `open_or_comment_issue` | Opens an issue for an error signature, or adds a note to the open one, once per run (scope `issues:write`) |

Every result has the same shape at the edge: the data it could get, plus an `unavailable` list.

## Scopes and writes

| Scope | Allows |
|---|---|
| `ci:read` | Runs, jobs, logs, suspect commits |
| `issues:read` | Issue and PR search, PRs for suspect commits |
| `ci:rerun` | `rerun_failed_jobs` |
| `issues:write` | `open_or_comment_issue` (together with `ci:read`, since it reads the run first) |

There is no admin scope. Each tool checks its own scope; a read tool without its scope returns
`missing_scope` in `unavailable`, a write tool returns `outcome: "refused"` and makes no GitHub call.
Every tool refuses any repo that is not in `CI_TRIAGE_REPOS`, and everything while that list is empty.
Entries are `owner/name` or `owner/*`. A bearer token can also carry its own list
(`mint_token.py team-x --scopes ci:read --repos 'team-x/*'`); a call must pass both.

### GitHub App instead of a token

Set `GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY_PATH` (or `GITHUB_APP_PRIVATE_KEY`). For each request
the server mints an installation token for the one repository involved, with read permissions, plus
`actions: write` only for a re-run and `issues: write` only for an issue write. Tokens are reused until
five minutes before they expire. The App needs read access to Actions, Contents, Issues, Pull requests
and Metadata, and write access to Actions and Issues if the write tools are used.

Writes are idempotent, so an agent that retries doesn't act twice:

- `rerun_failed_jobs` is keyed by repo, run id and run attempt. It only acts on a completed, failed
  attempt, and a second call for the same attempt returns `already_requested`. Once the re-run creates
  attempt 2, that attempt can be re-run in turn.
- `open_or_comment_issue` reads the run itself, works out its error signature, and hashes that into a
  marker (`citriage` plus 12 hex characters) that goes into the issue body. The model never supplies
  the signature, so rewording it can't create a second issue. It looks for an open issue with that marker before opening one, and
  puts a per-run marker in each note so the same run is noted once.
- Keys and locks live in a store: a file in `.ci-triage-state/` by default, or Redis when several
  replicas run. If the store is lost, the markers on GitHub are the fallback. See [docs/decisions/0001-scoped-idempotent-writes.md](docs/decisions/0001-scoped-idempotent-writes.md).

Over stdio there is no token, so the scopes come from `CI_TRIAGE_STDIO_SCOPES`, which defaults to
`ci:read,issues:read`: writes are off unless you turn them on.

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
- **Repo scope**: a repo outside `CI_TRIAGE_REPOS` (or the caller's own list) is refused before any request is made.
- **Secrets in logs**: GitHub masks only secrets it was told about. Before an excerpt reaches the
  model, GitHub tokens, AWS keys, JWTs, private-key blocks, common API keys, credentials in URLs and
  `password=`-style values become `[REDACTED:<kind>]`. One recorded pandas log had a
  `POSTGRES_PASSWORD` value in a docker command line.
- **Large runs**: jobs are paginated up to 1,000, grouped by failing step and error signature, and at
  most six logs are read, spread across the steps. Logs larger than `CI_TRIAGE_MAX_LOG_BYTES` are fetched
  as a byte range.
- **Switched off**: `CI_TRIAGE_DISABLED_SOURCES=github_issues,runbooks` makes those sources answer
  `disabled`, as if they were down. The eval uses this to check what the agent says when a source is missing.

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
| `CI_TRIAGE_REPOS` | Comma-separated `owner/name` or `owner/*` list the server may use. Empty means none. |
| `CI_TRIAGE_RUNBOOK_DIRS` | Directories of markdown runbooks, separated by `:`. This repo ships three example runbooks in `runbooks/`. |

Optional: `GITHUB_API_URL` (github.com by default; a GHES host gets `/api/v3`, a `*.ghe.com` host gets
`api.`), `CI_TRIAGE_STORE` (`file`, `memory` or `redis`), `CI_TRIAGE_REDIS_URL`, `CI_TRIAGE_ETAG_CACHE`
(on), `CI_TRIAGE_AUDIT_LOG` (stderr by default), `CI_TRIAGE_STDIO_SCOPES` (`ci:read,issues:read`), `CI_TRIAGE_DISABLED_SOURCES`,
`CI_TRIAGE_STATE_DIR` (`.ci-triage-state`), `CI_TRIAGE_GITHUB_TIMEOUT_S` (15), `CI_TRIAGE_LOG_TIMEOUT_S` (30),
`CI_TRIAGE_MAX_LOG_BYTES` (5000000), `CI_TRIAGE_MAX_RATE_LIMIT_WAIT_S` (10).

Install `uv sync --extra redis` for the Redis store.

### In Claude Code

Opening this folder in Claude Code picks up [.mcp.json](.mcp.json) and asks you to approve the
`ci-triage` server. To add it to Claude Code from anywhere else:

```bash
claude mcp add ci-triage -- uv run --directory /path/to/ci-triage-mcp ci-triage-mcp
```

The server reads `.env` from the directory it is started in.

### Over HTTP with tokens

```bash
uv run python scripts/mint_token.py viewer
uv run python scripts/mint_token.py maintainer
CI_TRIAGE_TOKENS_FILE=.ci-triage-state/tokens.json uv run ci-triage-mcp --http --port 8000
```

`mint_token.py` prints a token once and stores only its SHA-256 hash, with its scopes and a 30-day
expiry. `viewer` gets `ci:read issues:read`; `maintainer` gets all four scopes; any other name needs
`--scopes`. Clients send `Authorization: Bearer <token>` to `http://127.0.0.1:8000/mcp`. A request
without a valid token gets a 401 that points at the server's OAuth protected-resource metadata.

```bash
claude mcp add --transport http ci-triage http://127.0.0.1:8000/mcp --header "Authorization: Bearer <token>"
```

These are pre-shared tokens, not an OAuth flow: the server only verifies them. A real deployment would
swap `StaticTokenVerifier` for one that checks tokens from the team's identity provider.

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

The GitHub data is real. `tests/fixtures/recorded/` holds six runs recorded with
`scripts/record_run.py`:

- four failed runs of [pandas-dev/pandas](https://github.com/pandas-dev/pandas): a pixi environment
  that would not solve (49040804978), a Windows meson build with a bad subproject hash (49365992276), a
  Sphinx doc build that timed out calling the GitHub API (48846705540), and a PR run where 34 of its
  jobs failed (49305778162);
- two runs of [thatpratik/ai-helpdesk](https://github.com/thatpratik/ai-helpdesk), whose CI was added for
  this: a green `main` run (49418423824) and a red run (49418971999) on a short-lived branch whose one
  commit dropped a `.trim()` in category parsing. On that run, `triage_run` names the failing test, finds
  no green run on the branch, falls back to the last green `main` run, and lists exactly that one commit
  as the suspect. Most tests replay the first one and then break one source at a time. The 401 and 404 bodies
in `tests/fixtures/github/` are real GitHub answers too; the rate-limit body is copied from GitHub's
documented message because a real one can't be triggered on demand.

pandas was picked because its `main` branch actually goes red: 11 of the last 100 push runs had failed
when checked on 2026-12-14, against 0 or 1 for FastAPI, mypy, LangChain, Home Assistant and Poetry. Its
logs are also long (1,114 to 2,578 lines in the recorded jobs), which is what log trimming is for. The
server only reads from it.

### Recording real runs

```bash
uv run python scripts/record_run.py owner/name RUN_ID
```

This runs `triage_run` against the live API and saves every response it needed, plus the report it
produced, to `tests/fixtures/recorded/owner__name__RUN_ID/`. `tests/test_recorded.py` then replays each
recorded case offline and checks the report comes out the same. The recorder keeps only the API path
of a log (never the signed download URL), drops `email` and avatar fields, and keeps the last 3,000
lines of each log. Review a recording before committing it.

## What real data changed

Running against the recorded pandas failures found problems that the first, hand-written fixtures hid:

- **Issue search was broken.** GitHub's search API now rejects a query without `is:issue` or
  `is:pull-request` (HTTP 422), so every real triage came back with `invalid_input` for issues. The
  server now runs both searches in parallel and merges them. For the pixi failure, the top hit is
  pandas#72980, "CI: Pyarrow Nightly job fails at `pixi update`", the issue that tracks it.
- **Signatures picked the wrong line.** For the Sphinx failure it chose `raise ExtensionError(` over
  the line with the message. Lines with `SomeError: message` now come first, `raise` lines last, and
  memory addresses are dropped.
- **Search terms were noisy.** Words like `error` and `failed` were sent as search terms, and GitHub
  ANDs terms. They are now dropped, and if four terms find nothing the search retries with two. For
  the meson failure that retry finds one hit, pandas#72626, a PR that mentions `dragonbox`; whether it is the cause is not checked.
- **Runbooks matched on single common words.** A pixi failure matched "flaky tests" because both say
  "failed". Generic words are ignored and a hit needs a BM25 score of at least 2.0. The three example
  runbooks don't cover any of the pandas failures, and now none of them are returned.

- **Branch failures had no baseline.** A failure on a branch with no green run of its own returned no
  suspect commits. It now compares against the last green run on the default branch, and only looks
  at successful runs created before the failure (the first version looked at the latest 20, and an
  older pandas failure lost its baseline as newer runs arrived).
- **bun test output wasn't recognised.** The summary for the ai-helpdesk failure was `Expected:
  "refund"`. Failing-test lines from bun (`(fail) ...`) and Jest (`●`) now come first, so it reads
  `parseCategory accepts a known category with whitespace and case noise`.

On the first three recorded pandas logs (1,114, 1,784 and 2,578 lines), the excerpt sent to the model is 51 to 63
lines, between 2,225 and 3,067 characters, and contains the line that names the cause.

## Known limitations

- Tested on three real failures of one public repo so far. The Sphinx signature still leads with the
  exception name rather than the root cause (`Read timed out`), which is only in the excerpt.
- Error detection in logs is heuristic: it looks for `##[error]` lines and common patterns
  (`FAILED`, `ERROR`, `...Error:`, tracebacks, `npm ERR!`). Unusual tools may need more patterns.
- Logs are fetched for the first three failed jobs of a run only.
- Issue search sends the first four keywords of the error signature. GitHub ANDs search terms, so an
  issue worded differently from the error is missed.
- `find_suspect_changes` looks at the last 20 successful runs of the workflow, and looks up PRs for the
  first 10 commits only.
- Runbook search is keyword-based (BM25 over markdown sections), reads local folders only, and has no
  idea whether a runbook is stale.
- With the default file store, idempotency holds within one server process; several replicas need
  `CI_TRIAGE_STORE=redis`. GitHub search is eventually consistent, so if the store is lost the marker
  fallback can miss an issue opened seconds earlier.
- The GitHub App path is tested against mocked GitHub endpoints and a locally generated key, not a
  real installed App yet.
- Every audit line is written by the server process; nothing stops an operator from deleting the file.
  Ship it to an append-only log store in production.
- Not built yet, designed in [docs/enterprise.md](docs/enterprise.md): other CI providers (Azure DevOps
  Pipelines, GitLab, Jenkins), routing failures to owners via CODEOWNERS or Backstage, runbooks in
  Confluence or TechDocs, flaky-test detection across runs, human approval for re-runs on protected
  branches, and a container image with health checks.
- `open_or_comment_issue` only finds open issues; if the tracking issue was closed, it opens a new one.
