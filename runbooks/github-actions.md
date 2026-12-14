# GitHub Actions runner problems

## Job logs are missing or expired
Logs are deleted after the repository's retention period (90 days by default). Re-run the job to
get a fresh log, or use the run's annotations, which are kept longer.

## API rate limit exceeded
The `GITHUB_TOKEN` in a workflow has 1,000 requests per hour per repository. Personal tokens have
5,000. Wait for the reset time in `x-ratelimit-reset` rather than retrying in a loop.

## Process completed with exit code 137
The runner killed the process for using too much memory. Reduce test parallelism or move the job
to a larger runner.
