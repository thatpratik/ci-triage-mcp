# 2. Each source fails on its own, and says so

Date: 2026-12-15. Status: accepted.

## Context

A triage answer draws on three sources: GitHub Actions (runs, jobs, logs), GitHub Issues and PRs
(known issues, suspect commits and their PRs) and runbooks. They fail independently and often:

- the search API has its own, lower rate limit and answers 422 to queries it doesn't accept (real
  pandas data showed it now requires `is:issue` or `is:pull-request`);
- job logs expire after the retention period and then return 410 or 404;
- logs can be large (the recorded pandas jobs were 95 KB to 841 KB; some matrix runs have dozens of
  failed jobs);
- a token can lack the permission for one endpoint but not another;
- runbooks may simply not cover a failure.

If any one of these failures made the whole tool call fail, the agent would lose the evidence it
did get, and would be tempted to guess. If the server hid them, the agent would present an answer
built on half the evidence as if it were complete.

## Decision

- Every tool returns what it could get plus `unavailable: [{source, reason, detail, retry_after_s}]`.
  A tool never errors because one source did.
- Reasons are a fixed vocabulary (`rate_limited`, `logs_expired`, `unauthorized`, `forbidden`,
  `not_found`, `timeout`, `upstream_error`, `invalid_input`, `partial`, `disabled`, `missing_scope`,
  `repo_not_allowed`, `not_configured`) so an agent, an eval or a dashboard can act on them.
- Each source call has its own time limit, so a slow log download doesn't hold up issue search.
- A rate limit is retried once when the wait is ten seconds or less; longer waits are reported with
  `retry_after_s` instead of blocking the agent.
- Large logs are fetched as a byte range and cut to the failing step around the first error before
  they reach the model; secrets are redacted on the way.
- Missing evidence leads to a smaller query, not a guess: with no log, issue search uses the failed
  step names; with no matches for four keywords, it retries with two; with no green run on the
  branch, the baseline is the default branch.
- Sources can be switched off by configuration (`CI_TRIAGE_DISABLED_SOURCES`), so the behaviour with
  a source down can be tested and evaluated on purpose.

## Consequences

- The agent has to read `unavailable`. The server's instructions tell it to say which source was
  missing; the eval checks that it does, and that it doesn't state facts it could only have got from
  the missing source.
- Results are sometimes partial by design. A `partial` entry says what was cut (for example "logs
  read for 6 of 34 failed jobs").
- The fixed reason list must grow carefully: a new reason is a change to the tools' contract.
