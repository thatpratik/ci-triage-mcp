# MCP project plan: engineering-ops MCP server (2026-12-14)

Decided with the user: engineering-ops scenario, Python, Claude for the
reported eval and Groq for day-to-day testing, built in its own repo and
Claude Code session.

## Why this project
- Anthropic's FDE posting lists "MCP servers, sub-agents, and agent skills"
  as what an FDE builds for customers, and asks for Python first.
- The user's public GitHub has agent skills (skill-forge) and one measured AI
  system (ai-helpdesk), but no MCP work and almost no Python.

## The scenario
A team wants an agent (Claude Code, Claude Desktop, or their own) to help
triage failing builds: "Why did main go red?", "Is this a known issue?",
"Which change broke it?". The agent needs three systems, each real and each
failing in its own way:

| Source | Tools | How it fails |
|---|---|---|
| **GitHub Actions** (workflow runs, jobs, logs) | List recent runs; get a failed job's log, trimmed to the failing step; re-run failed jobs (write) | Rate limits (403/429), huge logs, logs expiring, token expiry |
| **GitHub Issues and PRs** | Search issues matching an error; find the PR or commit that introduced a failure; open or comment on an issue (write) | Pagination, rate limits, search quirks |
| **Runbooks / docs** (markdown in the repo) | Search and quote the matching runbook | Missing or stale docs, no match |

Target repos with real CI: the user's own (for example ai-helpdesk, after
adding a CI workflow that runs its tests), plus a public repo with frequent
CI failures for realistic data. Pick these in milestone 1.

## What makes it FDE-grade
1. **Access control.** Streamable HTTP with bearer-token auth (Python SDK
   `TokenVerifier` + `AuthSettings`). Scopes: `ci:read`, `ci:rerun`,
   `issues:read`, `issues:write`. Each write tool checks its own scope.
   Demo tokens "viewer" and "maintainer" show the difference.
2. **Each source fails on its own.** Tools return what they could get, plus
   `unavailable: [...]` with a reason, instead of failing the whole call.
   Timeouts per source, backoff on GitHub rate limits, log trimming so a
   200 MB log never reaches the model.
3. **Safe writes.** Re-running jobs and opening issues are idempotent per run
   ID / error signature, so a retrying agent doesn't re-run CI five times or
   open duplicate issues. Writes need an explicit scope; there is no "admin"
   catch-all.
4. **Eval.** About 25 triage tasks built from real past failures, scored on:
   right root cause, right tools, no write without scope, no duplicate
   writes, sensible answers when a source is down (some tasks run with a
   source switched off). Model is configurable: Groq (free tier) while
   building, Claude through the Anthropic API for the reported results.
5. **Write-ups.** README case study, 2 decision records (scoped writes and
   idempotency; per-source failure handling), and a 30-second demo GIF of
   Claude triaging a red build.

## Stack
Python 3.12+, official MCP Python SDK (`mcp`, `MCPServer`), stdio and
streamable HTTP; `httpx`; pytest with recorded GitHub API responses (no live
calls in unit tests); simple keyword/BM25 search for runbooks.

## Milestones
1. **Read-only, local.** Actions + Issues + runbooks over stdio, read tools,
   tests. Works in Claude Code.
2. **Remote and safe.** HTTP, tokens and scopes, write tools with
   idempotency, partial results when a source is down.
3. **Measured.** Eval set and runner (Groq while building, Claude for the
   reported run), one measured improvement, decision records, README case
   study, demo GIF.
4. **Shared.** Pin on GitHub; LinkedIn post through the linkedin-bot workflow.

## Rules for the build session
- No secrets in tracked files: tokens and keys in an ignored `.env` only.
  (The ai-helpdesk Groq key ended up in a tracked `.env.example`; don't
  repeat that.)
- No code comments (user's global rule). Explanations go in commit messages
  and docs.
- Nothing is pushed or published without the user's say-so. Creating the
  GitHub repo is the user's call.
- Report real numbers only; no eval result is written down before it is run.

## Sources
- Anthropic FDE posting: https://www.anthropic.com/careers/jobs/4985877008
- MCP Python SDK authorization docs: https://github.com/modelcontextprotocol/python-sdk/blob/main/docs/run/authorization.md
- FDE portfolio guidance: https://www.aicodex.to/articles/fde-portfolio-projects
