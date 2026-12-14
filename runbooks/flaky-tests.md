# Flaky tests

## How to tell a flaky test from a real failure
- Re-run only the failed jobs once. If it passes and the same commit failed before, treat it as flaky.
- Search issues for the test name with the `flaky` label before opening a new one.
- A failure that started on a specific commit and repeats on every run is not flaky: look at the suspect commits.

## Timeouts in integration tests
Tests that call external services time out under load. Look for `TimeoutError` or `ReadTimeout`
in the log. Mark the test with the `integration` marker and make sure it is skipped when the
service's credentials are not configured.

## Quarantine
Add `@pytest.mark.flaky` and an issue link. Quarantined tests must have an owner and an issue.
