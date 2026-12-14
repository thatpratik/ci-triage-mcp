# Running ci-triage-mcp in a large organisation

Status: design notes, 2026-12-15. The first section is built and tested; the rest is not built yet.

## Built

| Concern | What the server does |
|---|---|
| Repo access | `CI_TRIAGE_REPOS` denies everything when empty; entries are `owner/name` or `owner/*`. Bearer tokens can carry their own repo list, and a call must pass both lists. |
| Acting for the caller | With a GitHub App, each request gets an installation token limited to one repository and the permissions that request needs. A viewer's call can't write even if the server has a bug, because GitHub refuses it. |
| Scopes | `ci:read`, `issues:read`, `ci:rerun`, `issues:write`; no admin scope. |
| Secrets in logs | Excerpts are redacted (`[REDACTED:<kind>]`) before they reach the model. |
| Audit | One JSON line per tool call; OpenTelemetry spans if the SDK is installed. |
| Replicas | Idempotency keys, locks and the ETag cache live in a `Store`: memory, file or Redis. |
| Rate limits | Conditional requests (ETags); a short wait is retried once, a long one is reported. |
| Hosts | github.com, GitHub Enterprise Server (`/api/v3`) and `*.ghe.com` data residency. |
| Large runs | Jobs paginated to 1,000; failures grouped by step and signature; at most six logs read. |

## Not built yet

### Other CI providers

Split the server into a provider-neutral core (`Run`, `Job`, `FailedStep`, `LogExcerpt`, the
triage logic, redaction, the store) and one adapter per CI system. An adapter answers four
questions: recent runs, one run's failed jobs and steps, a job's log (with a byte range if the
system supports it), and the last green run of the same pipeline and branch.

| Provider | Notes |
|---|---|
| Azure DevOps Pipelines | Builds, timeline records for failed tasks, per-task logs. Auth with a Microsoft Entra service principal or managed identity rather than a PAT. "Re-run failed jobs" maps to retrying failed stages. |
| GitLab CI | Pipelines and jobs; job traces support byte ranges. Project access tokens per group. |
| Jenkins | Builds and console text (`progressiveText` gives ranges). No standard job matrix, so grouping by stage comes from the Pipeline graph API. |

Issue search and suspect commits stay with the code host (GitHub, Azure Repos, GitLab), so a
second interface covers that.

### Who owns a failure

Today the report names suspect commits and their PRs. The next step is an `owners` field:

1. Map the failing test or file path from the excerpt to a code path.
2. Look it up in `CODEOWNERS` at the failing commit (via the contents API, cached by ETag).
3. If the org runs Backstage, resolve the repo to a catalog `Component` and read its `owner`
   and on-call links instead.

Routing is a read; paging someone stays a human decision.

### Runbooks outside the repo

Behind a `RunbookSource` interface: local markdown (today), Confluence (CQL search over a space,
quote the matching section) and Backstage TechDocs (search API). Each source reports
`unavailable` like the others. Staleness: return each page's last-updated date, so the agent can
say "this runbook is two years old".

### Flaky tests across runs

Store one record per failed job: workflow, job name, error signature, commit, attempt, outcome of
any re-run. A signature that failed and then passed on re-run of the same commit, more than N times
in 30 days, is flaky; a signature that starts on one commit and repeats on every run is not. The
triage report would then say "this failure was flaky 7 times in the last 30 days" with evidence,
instead of leaving the agent to guess. Needs the shared store and a retention policy.

### Human approval for re-runs on protected branches

`rerun_failed_jobs` on a protected branch (from the branch protection or rulesets API) would return
`outcome: "needs_approval"` with an approval id instead of acting. An approver confirms through the
MCP client's elicitation, or a Slack or Teams message, and the server then re-runs once under the
same idempotency key. The audit line records both the requester and the approver.

### Deployment

- One stateless container image (`uv` build, non-root user, read-only filesystem), configured only
  by environment variables and mounted secrets: the App private key from a secret store, never an
  image layer.
- `CI_TRIAGE_STORE=redis` for more than one replica; Redis also holds the ETag cache.
- Health: `/healthz` (process up) and `/readyz` (store reachable, App JWT can list installations).
- Behind the organisation's ingress with TLS. The token verifier swaps from the static file to the
  identity provider (Entra ID, Okta) with `validate_token_resource` on.
- Audit lines go to stdout of a sidecar or a log shipper, not the MCP wire; spans to the OTel
  collector.
