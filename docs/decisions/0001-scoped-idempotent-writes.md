# 1. Scoped, idempotent write tools

Date: 2026-12-14. Status: accepted.

## Context

An agent triaging CI will want to re-run a flaky job or record what it found in an issue. Agents
retry: a timeout, a crash between turns or a confused plan can send the same call several times. A
re-run costs CI minutes and can hide a real failure. A duplicate issue is noise that a person has to
clean up. Different callers also need different rights: someone asking "why is main red?" should not
be able to re-run CI.

## Decision

- Four scopes: `ci:read`, `issues:read`, `ci:rerun`, `issues:write`. No admin scope. Each tool checks
  the one scope it needs, so adding a tool can't widen what an existing token can do.
- Write tools only act on repos in `CI_TRIAGE_REPOS`, and do nothing while that list is empty.
- Each write has an idempotency key built from what it acts on, not from the request:
  - re-run: repo, run id, run attempt. GitHub's own state is checked first (in progress or green means
    no re-run).
  - issue: a hash of the normalised error signature, written into the issue body as a marker, plus a
    per-run marker in each note.
- Keys are recorded in a local ledger after GitHub accepts the write. Checks and writes happen under
  one lock, so concurrent calls in one process act once. The markers on GitHub let a server with a lost
  ledger find its earlier work.
- Refusals and failures are results (`outcome: "refused"` or `"failed"` with a reason), not exceptions,
  so the agent can tell the user what happened.

## Consequences

- A retried call returns the earlier outcome instead of acting again.
- The ledger is per process. Running several replicas needs a shared store (for example Redis with
  `SET NX`) before this holds across them.
- GitHub search is eventually consistent, so two processes without a shared ledger could each open an
  issue within a few seconds of each other.
- A failure that keeps recurring after its issue was closed opens a new issue rather than reopening
  the old one. That is deliberate: closed issues are the team's decision.
